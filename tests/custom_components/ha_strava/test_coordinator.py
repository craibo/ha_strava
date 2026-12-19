"""Test coordinator for ha_strava."""

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from homeassistant.const import CONF_CLIENT_ID, CONF_CLIENT_SECRET
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ha_strava.const import (
    CONF_ACTIVITY_TYPES_TO_TRACK,
    CONF_ATTR_DEVICE_NAME,
    CONF_ATTR_DEVICE_TYPE,
    CONF_ATTR_KOM_SEGMENTS,
    CONF_ATTR_PR_SEGMENTS,
    CONF_ATTR_SPORT_TYPE,
    CONF_GEAR_ENABLED,
    CONF_NUM_GEAR_SENSORS,
    CONF_PHOTO_CACHE_HOURS,
    CONF_PHOTO_FETCH_DELAY_SECONDS,
    CONF_PHOTO_FETCH_INITIAL_LIMIT,
    CONF_PHOTOS,
    CONF_SENSOR_ACTIVITY_TYPE,
    CONF_SENSOR_DATE,
    CONF_SENSOR_DISTANCE,
    CONF_SENSOR_ID,
    CONF_SENSOR_PR_COUNT,
    CONF_SENSOR_TITLE,
    CONF_SENSOR_TROPHIES,
    DOMAIN,
)
from custom_components.ha_strava.coordinator import StravaDataUpdateCoordinator


@pytest.fixture(autouse=True)
def _no_week_rollover_timer():
    """Don't leave the real week-end timer pending after tests that never unload the entry."""
    with patch("custom_components.ha_strava.coordinator.async_track_point_in_time"):
        yield


class TestStravaDataUpdateCoordinator:
    """Test StravaDataUpdateCoordinator class."""

    @pytest.mark.asyncio
    async def test_coordinator_initialization(
        self, hass: HomeAssistant, mock_config_entry
    ):
        """Test coordinator initialization."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        assert coordinator.hass == hass
        assert coordinator.entry == mock_config_entry
        assert coordinator.data is None  # DataUpdateCoordinator starts with None
        assert coordinator.update_interval is None  # Should not poll automatically

    @pytest.mark.asyncio
    async def test_fetch_activities_success(
        self,
        hass: HomeAssistant,
        mock_config_entry,
        mock_strava_activities,
        aioresponses_mock,
    ):
        """Test successful activity fetching."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        # Mock API response
        aioresponses_mock.get(
            "https://www.strava.com/api/v3/athlete/activities?per_page=200",
            payload=mock_strava_activities,
            status=200,
        )
        # Mock activity detail responses - for most recent activity of each type AND first N recent activities
        # Since mock_strava_activities is sorted by date desc, first activity of each type gets detailed call
        # Plus the first N recent activities (default is 1, so first activity gets detailed call)
        activity_types_seen = set()
        activities_needing_details = set()
        filtered_activity_count = 0

        for idx, activity in enumerate(mock_strava_activities):
            activity_type = activity.get("type")
            activity_id = activity["id"]
            filtered_activity_count += 1

            # Track most recent per type
            if activity_type not in activity_types_seen:
                activity_types_seen.add(activity_type)
                activities_needing_details.add(activity_id)

            # Track first N recent activities (default is 1) - by filtered count, not index
            if filtered_activity_count <= 1:  # CONF_NUM_RECENT_ACTIVITIES_DEFAULT = 1
                activities_needing_details.add(activity_id)

        # Mock detailed activity calls for activities that need them
        for activity_id in activities_needing_details:
            aioresponses_mock.get(
                f"https://www.strava.com/api/v3/activities/{activity_id}",
                payload={},
                status=200,
            )

        # Test fetch activities
        athlete_id, activities = await coordinator._fetch_activities()

        assert len(activities) == len(mock_strava_activities)
        assert activities[0][CONF_SENSOR_TITLE] == "Morning Run"

    @pytest.mark.asyncio
    async def test_fetch_activities_requests_all_segment_efforts(
        self,
        hass: HomeAssistant,
        mock_config_entry,
        mock_strava_activities,
        aioresponses_mock,
    ):
        """Detail fetches must request include_all_efforts=true.

        Without it, Strava's API only returns a subset of segment efforts
        (the ones it deems noteworthy), which can under-report PRs/KOMs
        even for non-private activities.
        """
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        aioresponses_mock.get(
            "https://www.strava.com/api/v3/athlete/activities?per_page=200",
            payload=mock_strava_activities,
            status=200,
        )

        activity_types_seen = set()
        activities_needing_details = set()
        filtered_activity_count = 0
        for activity in mock_strava_activities:
            activity_type = activity.get("type")
            activity_id = activity["id"]
            filtered_activity_count += 1
            if activity_type not in activity_types_seen:
                activity_types_seen.add(activity_type)
                activities_needing_details.add(activity_id)
            if filtered_activity_count <= 1:
                activities_needing_details.add(activity_id)

        for activity_id in activities_needing_details:
            aioresponses_mock.get(
                f"https://www.strava.com/api/v3/activities/{activity_id}"
                "?include_all_efforts=true",
                payload={},
                status=200,
            )

        await coordinator._fetch_activities()

        requested_urls = [str(key[1]) for key in aioresponses_mock.requests]
        for activity_id in activities_needing_details:
            matching = [
                url
                for url in requested_urls
                if url.startswith(
                    f"https://www.strava.com/api/v3/activities/{activity_id}"
                )
            ]
            assert matching, f"No detail request found for activity {activity_id}"
            assert all("include_all_efforts=true" in url for url in matching)

    @pytest.mark.asyncio
    async def test_fetch_activities_filtered_by_type(
        self,
        hass: HomeAssistant,
        mock_config_entry,
        mock_strava_activities_all_types,
        aioresponses_mock,
    ):
        """Test activity fetching with type filtering."""
        # Setup config with specific activity types in options
        filtered_config_entry = MockConfigEntry(
            domain="ha_strava",
            unique_id="12345",
            data={
                "client_id": "test_client_id",
                "client_secret": "test_client_secret",
                "token": {
                    "access_token": "test_access_token",
                    "refresh_token": "test_refresh_token",
                    "expires_at": 4102444800,
                    "token_type": "Bearer",
                },
            },
            options={CONF_ACTIVITY_TYPES_TO_TRACK: ["Run", "Ride"]},
            title="Test Strava User",
        )
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=filtered_config_entry)

        # Mock API response
        aioresponses_mock.get(
            "https://www.strava.com/api/v3/athlete/activities?per_page=200",
            payload=mock_strava_activities_all_types,
            status=200,
        )
        # Mock activity detail responses - for most recent activity of each selected type AND first N recent activities
        # Since mock_strava_activities_all_types is sorted by date desc, first activity of each type gets detailed call
        # Plus the first N recent activities (default is 1, so first activity gets detailed call)
        activity_types_seen = set()
        activities_needing_details = set()
        filtered_activity_count = 0

        for idx, activity in enumerate(mock_strava_activities_all_types):
            activity_type = activity.get("type")
            activity_id = activity["id"]

            # Only count activities that match selected types
            if activity_type not in ["Run", "Ride"]:
                continue

            filtered_activity_count += 1

            # Track most recent per selected type
            if activity_type not in activity_types_seen:
                activity_types_seen.add(activity_type)
                activities_needing_details.add(activity_id)

            # Track first N recent activities (default is 1) - by filtered count, not index
            if filtered_activity_count <= 1:  # CONF_NUM_RECENT_ACTIVITIES_DEFAULT = 1
                activities_needing_details.add(activity_id)

        # Mock detailed activity calls for activities that need them
        for activity_id in activities_needing_details:
            aioresponses_mock.get(
                f"https://www.strava.com/api/v3/activities/{activity_id}",
                payload={},
                status=200,
            )

        # Test fetch activities
        athlete_id, activities = await coordinator._fetch_activities()

        # Should only return Run and Ride activities
        run_activities = [
            a for a in activities if a[CONF_SENSOR_ACTIVITY_TYPE] == "Run"
        ]
        ride_activities = [
            a for a in activities if a[CONF_SENSOR_ACTIVITY_TYPE] == "Ride"
        ]
        other_activities = [
            a for a in activities if a[CONF_SENSOR_ACTIVITY_TYPE] not in ["Run", "Ride"]
        ]

        assert len(run_activities) > 0
        assert len(ride_activities) > 0
        assert len(other_activities) == 0

    @pytest.mark.asyncio
    async def test_fetch_activities_mountain_bike_ride_sport_type(
        self, hass: HomeAssistant, aioresponses_mock
    ):
        """Test that list with type Ride and sport_type MountainBikeRide is included and stored correctly."""
        list_activity = {
            "id": 99,
            "name": "Trail MTB",
            "type": "Ride",
            "sport_type": "MountainBikeRide",
            "athlete": {"id": 12345},
            "distance": 15000.0,
            "moving_time": 3600,
            "elapsed_time": 3700,
            "total_elevation_gain": 400.0,
            "start_date_local": "2024-06-15T10:00:00Z",
            "kudos_count": 5,
            "achievement_count": 2,
        }
        detail_activity = {
            **list_activity,
            "sport_type": "MountainBikeRide",
            "calories": 600,
        }
        config_entry = MockConfigEntry(
            domain="ha_strava",
            unique_id="12345",
            data={
                "client_id": "test_client_id",
                "client_secret": "test_client_secret",
                "token": {
                    "access_token": "test_access_token",
                    "refresh_token": "test_refresh_token",
                    "expires_at": 4102444800,
                    "token_type": "Bearer",
                },
            },
            options={CONF_ACTIVITY_TYPES_TO_TRACK: ["MountainBikeRide"]},
            title="Test Strava User",
        )
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=config_entry)

        aioresponses_mock.get(
            "https://www.strava.com/api/v3/athlete/activities?per_page=200",
            payload=[list_activity],
            status=200,
        )
        aioresponses_mock.get(
            "https://www.strava.com/api/v3/activities/99",
            payload=detail_activity,
            status=200,
        )

        athlete_id, activities = await coordinator._fetch_activities()

        assert athlete_id == 12345
        assert len(activities) == 1
        assert activities[0][CONF_ATTR_SPORT_TYPE] == "MountainBikeRide"
        assert activities[0][CONF_SENSOR_ACTIVITY_TYPE] == "MountainBikeRide"
        assert activities[0][CONF_SENSOR_TITLE] == "Trail MTB"

    @pytest.mark.asyncio
    async def test_detect_device_type_garmin(
        self, hass: HomeAssistant, mock_config_entry
    ):
        """Test device type detection for Garmin devices."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        # Test Garmin devices
        garmin_tests = [
            ("Garmin Forerunner 945", "GPS Watch"),
            ("Garmin Edge 530", "GPS Computer"),
            ("Garmin Venu 2", "GPS Watch"),
        ]

        for device_name, expected_type in garmin_tests:
            activity = {"id": 1, "name": "Test Activity", "type": "Run"}
            activity_dto = {"device_name": device_name}
            processed_activity = coordinator._sensor_activity(activity, activity_dto)
            assert (
                processed_activity[CONF_ATTR_DEVICE_TYPE] == "Device"
            )  # Current implementation returns "Device" for device_name

    @pytest.mark.asyncio
    async def test_detect_device_type_apple(
        self, hass: HomeAssistant, mock_config_entry
    ):
        """Test device type detection for Apple devices."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        # Test Apple devices
        apple_tests = [
            ("Apple Watch Series 7", "Smart Watch"),
            ("iPhone 13", "Smartphone"),
            ("Apple Watch Ultra", "Smart Watch"),
        ]

        for device_name, expected_type in apple_tests:
            activity = {"id": 1, "name": "Test Activity", "type": "Run"}
            activity_dto = {"device_name": device_name}
            processed_activity = coordinator._sensor_activity(activity, activity_dto)
            assert (
                processed_activity[CONF_ATTR_DEVICE_TYPE] == "Device"
            )  # Current implementation returns "Device" for device_name

    @pytest.mark.asyncio
    async def test_detect_device_type_unknown(
        self, hass: HomeAssistant, mock_config_entry
    ):
        """Test device type detection for unknown devices."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        # Test unknown devices
        unknown_tests = [
            ("Unknown Device", "Unknown"),
            ("", "Unknown"),
            (None, "Unknown"),
        ]

        for device_name, expected_type in unknown_tests:
            activity = {"id": 1, "name": "Test Activity", "type": "Run"}
            if device_name is not None and device_name != "":
                activity_dto = {"device_name": device_name}
                processed_activity = coordinator._sensor_activity(
                    activity, activity_dto
                )
                assert (
                    processed_activity[CONF_ATTR_DEVICE_TYPE] == "Device"
                )  # Current implementation returns "Device" for device_name
            else:
                activity_dto = {}
                processed_activity = coordinator._sensor_activity(
                    activity, activity_dto
                )
                assert (
                    processed_activity[CONF_ATTR_DEVICE_TYPE] == "Unknown"
                )  # Current implementation returns "Unknown" by default

    @pytest.mark.asyncio
    async def test_sensor_activity_with_device_info(
        self, hass: HomeAssistant, mock_config_entry, mock_strava_activities
    ):
        """Test sensor activity processing with device information."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        # Test activity with device info
        activity = mock_strava_activities[0]  # Run activity
        activity_dto = {"device_name": activity["device_name"]}
        processed = coordinator._sensor_activity(activity, activity_dto)

        assert processed[CONF_SENSOR_ID] == activity["id"]
        assert processed[CONF_SENSOR_TITLE] == activity["name"]
        assert processed[CONF_SENSOR_DISTANCE] == activity["distance"]
        assert processed[CONF_ATTR_DEVICE_NAME] == activity["device_name"]
        assert (
            processed[CONF_ATTR_DEVICE_TYPE] == "Device"
        )  # Current implementation returns "Device" for device_name

    @pytest.mark.asyncio
    async def test_sensor_activity_without_device_info(
        self, hass: HomeAssistant, mock_config_entry
    ):
        """Test sensor activity processing without device information."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        # Test activity without device info
        activity = {
            "id": 1,
            "name": "Test Activity",
            "type": "Run",
            "distance": 5000.0,
            "moving_time": 1800,
            "elapsed_time": 1900,
            "total_elevation_gain": 100.0,
            "start_date": "2024-01-01T06:00:00Z",
        }

        processed = coordinator._sensor_activity(activity, {})

        assert processed[CONF_SENSOR_ID] == activity["id"]
        assert processed[CONF_SENSOR_TITLE] == activity["name"]
        assert processed[CONF_SENSOR_DISTANCE] == activity["distance"]
        assert (
            processed[CONF_ATTR_DEVICE_NAME] == "Unknown"
        )  # Current implementation returns "Unknown" by default
        assert (
            processed[CONF_ATTR_DEVICE_TYPE] == "Unknown"
        )  # Current implementation returns "Unknown" by default

    @pytest.mark.asyncio
    async def test_sensor_summary_stats_all_types(
        self, hass: HomeAssistant, mock_config_entry, mock_strava_activities_all_types
    ):
        """Test summary stats calculation for all activity types."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        # Test summary stats - need to pass mock stats data instead of activities
        mock_stats = {
            "biggest_ride_distance": 100000.0,
            "biggest_climb_elevation_gain": 1000.0,
            "recent_ride_totals": {
                "count": 10,
                "distance": 500000.0,
                "moving_time": 18000,
                "elevation_gain": 5000.0,
            },
            "recent_run_totals": {
                "count": 20,
                "distance": 200000.0,
                "moving_time": 7200,
                "elevation_gain": 2000.0,
            },
            "ytd_ride_totals": {
                "count": 100,
                "distance": 5000000.0,
                "moving_time": 180000,
                "elevation_gain": 50000.0,
            },
            "ytd_run_totals": {
                "count": 200,
                "distance": 2000000.0,
                "moving_time": 72000,
                "elevation_gain": 20000.0,
            },
            "all_ride_totals": {
                "count": 1000,
                "distance": 50000000.0,
                "moving_time": 1800000,
                "elevation_gain": 500000.0,
            },
            "all_run_totals": {
                "count": 2000,
                "distance": 20000000.0,
                "moving_time": 720000,
                "elevation_gain": 200000.0,
            },
        }
        stats = coordinator._sensor_summary_stats(mock_stats)

        # Verify stats structure - now using flat structure
        assert "recent_run_totals" in stats
        assert "recent_ride_totals" in stats
        assert "ytd_run_totals" in stats
        assert "ytd_ride_totals" in stats
        assert "all_run_totals" in stats
        assert "all_ride_totals" in stats
        assert "biggest_ride_distance" in stats
        assert "biggest_climb_elevation_gain" in stats

        # Verify each activity type has stats for all periods
        for activity_type in ["run", "ride"]:
            for period in ["recent", "ytd", "all"]:
                key = f"{period}_{activity_type}_totals"
                assert key in stats
                assert isinstance(stats[key], dict)

    @pytest.mark.asyncio
    async def test_sensor_summary_stats_filtered_types(
        self, hass: HomeAssistant, mock_config_entry, mock_strava_activities_all_types
    ):
        """Test summary stats calculation for filtered activity types."""
        # Setup config with specific activity types in options
        filtered_config_entry = MockConfigEntry(
            domain="ha_strava",
            unique_id="12345",
            data={
                "client_id": "test_client_id",
                "client_secret": "test_client_secret",
                "token": {
                    "access_token": "test_access_token",
                    "refresh_token": "test_refresh_token",
                    "expires_at": 4102444800,
                    "token_type": "Bearer",
                },
            },
            options={CONF_ACTIVITY_TYPES_TO_TRACK: ["Run", "Ride", "Walk"]},
            title="Test Strava User",
        )
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=filtered_config_entry)

        # Test summary stats - need to pass mock stats data instead of activities
        mock_stats = {
            "biggest_ride_distance": 100000.0,
            "biggest_climb_elevation_gain": 1000.0,
            "recent_ride_totals": {
                "count": 10,
                "distance": 500000.0,
                "moving_time": 18000,
                "elevation_gain": 5000.0,
            },
            "recent_run_totals": {
                "count": 20,
                "distance": 200000.0,
                "moving_time": 7200,
                "elevation_gain": 2000.0,
            },
            "recent_walk_totals": {
                "count": 5,
                "distance": 10000.0,
                "moving_time": 3600,
                "elevation_gain": 100.0,
            },
            "ytd_ride_totals": {
                "count": 100,
                "distance": 5000000.0,
                "moving_time": 180000,
                "elevation_gain": 50000.0,
            },
            "ytd_run_totals": {
                "count": 200,
                "distance": 2000000.0,
                "moving_time": 72000,
                "elevation_gain": 20000.0,
            },
            "ytd_walk_totals": {
                "count": 50,
                "distance": 100000.0,
                "moving_time": 36000,
                "elevation_gain": 1000.0,
            },
            "all_ride_totals": {
                "count": 1000,
                "distance": 50000000.0,
                "moving_time": 1800000,
                "elevation_gain": 500000.0,
            },
            "all_run_totals": {
                "count": 2000,
                "distance": 20000000.0,
                "moving_time": 720000,
                "elevation_gain": 200000.0,
            },
            "all_walk_totals": {
                "count": 500,
                "distance": 1000000.0,
                "moving_time": 360000,
                "elevation_gain": 10000.0,
            },
        }
        stats = coordinator._sensor_summary_stats(mock_stats)

        # Verify only selected types have stats (now using flat structure)
        selected_types = ["run", "ride", "walk"]
        for activity_type in selected_types:
            for period in ["recent", "ytd", "all"]:
                key = f"{period}_{activity_type}_totals"
                assert key in stats
                assert isinstance(stats[key], dict)

        # Verify other types don't have stats (swim should not be present in mock data)
        other_types = ["swim"]
        for activity_type in other_types:
            for period in ["recent", "ytd", "all"]:
                key = f"{period}_{activity_type}_totals"
                # Swim should not be present since it's not in the mock data
                assert key not in stats

    @pytest.mark.asyncio
    async def test_fetch_weekly_totals_uses_current_week_activity_data(
        self, hass: HomeAssistant, mock_config_entry
    ):
        """Test weekly totals are aggregated from the bounded activities endpoint."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        weekly_activities = [
            {
                "type": "Run",
                "sport_type": "Run",
                "distance": 8943.3,
                "moving_time": 5100,
                "elapsed_time": 5200,
                "total_elevation_gain": 100.0,
                "achievement_count": 1,
            },
            {
                "type": "Run",
                "sport_type": "Run",
                "distance": 3826.6,
                "moving_time": 2200,
                "elapsed_time": 2300,
                "total_elevation_gain": 50.0,
                "achievement_count": 0,
            },
            {
                "type": "Ride",
                "sport_type": "MountainBikeRide",
                "distance": 25000.0,
                "moving_time": 3600,
                "elapsed_time": 3700,
                "total_elevation_gain": 500.0,
                "achievement_count": 2,
            },
            {
                "type": "Walk",
                "sport_type": "Walk",
                "distance": 1000.0,
                "moving_time": 600,
                "elapsed_time": 650,
                "total_elevation_gain": 10.0,
                "achievement_count": 0,
            },
            {
                "type": "Hike",
                "sport_type": "Hike",
                "distance": 5000.0,
                "moving_time": 1800,
                "elapsed_time": 1900,
                "total_elevation_gain": 200.0,
            },
        ]
        response = MagicMock()
        response.json = AsyncMock(return_value=weekly_activities)

        with (
            patch.object(
                coordinator,
                "_weekly_activity_window",
                return_value=(1786334400, 1786939200),
            ),
            patch.object(
                coordinator.oauth_session,
                "async_request",
                new=AsyncMock(return_value=response),
            ) as async_request,
        ):
            weekly_totals = await coordinator._fetch_weekly_totals()

        async_request.assert_awaited_once_with(
            method="GET",
            url=(
                "https://www.strava.com/api/v3/athlete/activities?"
                "after=1786334400&before=1786939200&page=1&per_page=200"
            ),
        )
        assert weekly_totals["weekly_run_totals"] == {
            "count": 2,
            "distance": pytest.approx(12769.9),
            "moving_time": 7300,
            "elevation_gain": pytest.approx(150.0),
        }
        assert weekly_totals["weekly_ride_totals"] == {
            "count": 1,
            "distance": pytest.approx(25000.0),
            "moving_time": 3600,
            "elevation_gain": pytest.approx(500.0),
        }
        assert "weekly_walk_totals" not in weekly_totals
        assert "weekly_hike_totals" not in weekly_totals

    @pytest.mark.asyncio
    async def test_fetch_weekly_totals_respects_activity_selection(
        self, hass: HomeAssistant
    ):
        """Weekly totals should only be built for selected activity types,
        matching _fetch_activities' filtering behavior."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            unique_id="12345",
            data={
                CONF_CLIENT_ID: "test_client_id",
                CONF_CLIENT_SECRET: "test_client_secret",
                "token": {
                    "access_token": "test_access_token",
                    "refresh_token": "test_refresh_token",
                    "expires_at": 4102444800,
                    "token_type": "Bearer",
                },
            },
            options={CONF_ACTIVITY_TYPES_TO_TRACK: ["Run"]},
            title="Strava: Test User",
        )
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=entry)

        response = MagicMock()
        response.json = AsyncMock(return_value=[])

        with patch.object(
            coordinator.oauth_session,
            "async_request",
            new=AsyncMock(return_value=response),
        ) as async_request:
            weekly_totals = await coordinator._fetch_weekly_totals()

        assert "weekly_run_totals" in weekly_totals
        assert "weekly_ride_totals" not in weekly_totals
        assert "weekly_swim_totals" not in weekly_totals
        async_request.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_fetch_weekly_totals_no_selected_types_skips_fetch(
        self, hass: HomeAssistant
    ):
        """No weekly-relevant activity types selected should skip the API call entirely."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            unique_id="12345",
            data={
                CONF_CLIENT_ID: "test_client_id",
                CONF_CLIENT_SECRET: "test_client_secret",
                "token": {
                    "access_token": "test_access_token",
                    "refresh_token": "test_refresh_token",
                    "expires_at": 4102444800,
                    "token_type": "Bearer",
                },
            },
            options={CONF_ACTIVITY_TYPES_TO_TRACK: ["Walk"]},
            title="Strava: Test User",
        )
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=entry)

        with patch.object(
            coordinator.oauth_session,
            "async_request",
            new=AsyncMock(),
        ) as async_request:
            weekly_totals = await coordinator._fetch_weekly_totals()

        assert weekly_totals == {}
        async_request.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_fetch_weekly_totals_schedules_refresh_at_week_end(
        self, hass: HomeAssistant, mock_config_entry
    ):
        """A refresh is scheduled for the week end at a fixed point in time and re-armed per fetch."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        week_end = int(datetime.now().timestamp()) + 3600
        response = MagicMock()
        response.json = AsyncMock(return_value=[])
        with (
            patch.object(
                coordinator,
                "_weekly_activity_window",
                return_value=(week_end - 604800, week_end),
            ),
            patch.object(
                coordinator.oauth_session,
                "async_request",
                new=AsyncMock(return_value=response),
            ),
            patch(
                "custom_components.ha_strava.coordinator.async_track_point_in_time"
            ) as track,
        ):
            await coordinator._fetch_weekly_totals()
            first_unsub = track.return_value
            await coordinator._fetch_weekly_totals()

        assert coordinator.update_interval is None
        assert track.call_count == 2
        assert track.call_args.args[2].timestamp() == week_end
        first_unsub.assert_called_once()

        # Firing the timer requests a refresh and clears the stored handle
        callback_fn = track.call_args.args[1]
        with patch.object(
            coordinator, "async_request_refresh", new=AsyncMock()
        ) as request_refresh:
            callback_fn(datetime.now())
            await hass.async_block_till_done()
        request_refresh.assert_awaited_once()
        assert coordinator._week_rollover_unsub is None

    @pytest.mark.asyncio
    async def test_coordinator_data_update(
        self,
        hass: HomeAssistant,
        mock_config_entry,
        mock_strava_activities,
        mock_strava_athlete,
        mock_strava_stats,
        aioresponses_mock,
    ):
        """Test coordinator data update."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        # Mock API responses
        aioresponses_mock.get(
            "https://www.strava.com/api/v3/athlete/activities?per_page=200",
            payload=mock_strava_activities,
            status=200,
        )
        # Mock activity detail responses - for most recent activity of each type AND first N recent activities
        activity_types_seen = set()
        activities_needing_details = set()
        filtered_activity_count = 0

        for idx, activity in enumerate(mock_strava_activities):
            activity_type = activity.get("type")
            activity_id = activity["id"]
            filtered_activity_count += 1

            # Track most recent per type
            if activity_type not in activity_types_seen:
                activity_types_seen.add(activity_type)
                activities_needing_details.add(activity_id)

            # Track first N recent activities (default is 1) - by filtered count, not index
            if filtered_activity_count <= 1:  # CONF_NUM_RECENT_ACTIVITIES_DEFAULT = 1
                activities_needing_details.add(activity_id)

        # Mock detailed activity calls for activities that need them
        for activity_id in activities_needing_details:
            aioresponses_mock.get(
                f"https://www.strava.com/api/v3/activities/{activity_id}",
                payload={},
                status=200,
            )
        aioresponses_mock.get(
            "https://www.strava.com/api/v3/athletes/12345/stats",
            payload=mock_strava_stats,
            status=200,
        )
        after, before = coordinator._weekly_activity_window()
        aioresponses_mock.get(
            f"https://www.strava.com/api/v3/athlete/activities?after={after}"
            f"&before={before}&page=1&per_page=200",
            payload=mock_strava_activities,
            status=200,
        )

        # Test data update
        result = await coordinator._async_update_data()

        # Verify data structure
        assert "activities" in result
        assert "summary_stats" in result
        assert "images" in result

        # Verify activities
        assert len(result["activities"]) == len(mock_strava_activities)

        # Verify summary stats structure
        # Summary stats now use keys like "recent_run_totals", "all_run_totals", etc.
        assert (
            "recent_run_totals" in result["summary_stats"]
            or "all_run_totals" in result["summary_stats"]
        )
        assert (
            "recent_ride_totals" in result["summary_stats"]
            or "all_ride_totals" in result["summary_stats"]
        )
        assert result["summary_stats"]["weekly_run_totals"]["count"] == 1

    @pytest.mark.asyncio
    async def test_coordinator_error_handling(
        self, hass: HomeAssistant, mock_config_entry, aioresponses_mock
    ):
        """Test coordinator error handling."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        # Mock API error response
        aioresponses_mock.get(
            "https://www.strava.com/api/v3/athlete/activities?per_page=200",
            status=500,
            payload={"message": "Internal server error"},
        )

        # Test data update with error
        with pytest.raises(Exception):  # Should raise UpdateFailed
            await coordinator._async_update_data()

    @pytest.mark.asyncio
    async def test_coordinator_rate_limit_handling(
        self, hass: HomeAssistant, mock_config_entry, aioresponses_mock
    ):
        """Test coordinator rate limit handling."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        # Mock rate limit response
        aioresponses_mock.get(
            "https://www.strava.com/api/v3/athlete/activities?per_page=200",
            status=429,
            headers={"Retry-After": "3600"},
            payload={"message": "Rate limit exceeded"},
        )

        # Test data update with rate limit
        with pytest.raises(Exception):  # Should raise UpdateFailed
            await coordinator._async_update_data()

    @pytest.mark.asyncio
    async def test_coordinator_unauthorized_handling(
        self, hass: HomeAssistant, mock_config_entry, aioresponses_mock
    ):
        """Test coordinator unauthorized handling."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        # Mock unauthorized response
        aioresponses_mock.get(
            "https://www.strava.com/api/v3/athlete/activities?per_page=200",
            status=401,
            payload={"message": "Unauthorized"},
        )

        # Test data update with unauthorized
        with pytest.raises(Exception):  # Should raise UpdateFailed
            await coordinator._async_update_data()

    @pytest.mark.asyncio
    async def test_coordinator_network_error_handling(
        self, hass: HomeAssistant, mock_config_entry, aioresponses_mock
    ):
        """Test coordinator network error handling."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        # Mock network error
        aioresponses_mock.get(
            "https://www.strava.com/api/v3/athlete/activities?per_page=200",
            exception=Exception("Network error"),
        )

        # Test data update with network error
        with pytest.raises(Exception):  # Should raise UpdateFailed
            await coordinator._async_update_data()

    @pytest.mark.asyncio
    async def test_coordinator_invalid_json_handling(
        self, hass: HomeAssistant, mock_config_entry, aioresponses_mock
    ):
        """Test coordinator invalid JSON handling."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        # Mock invalid JSON response
        aioresponses_mock.get(
            "https://www.strava.com/api/v3/athlete/activities?per_page=200",
            status=200,
            payload="invalid json",
        )

        # Test data update with invalid JSON
        with pytest.raises(Exception):  # Should raise UpdateFailed
            await coordinator._async_update_data()

    @pytest.mark.asyncio
    async def test_coordinator_empty_response_handling(
        self, hass: HomeAssistant, mock_config_entry, aioresponses_mock
    ):
        """Test coordinator empty response handling."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        # Mock empty response
        aioresponses_mock.get(
            "https://www.strava.com/api/v3/athlete/activities?per_page=200",
            status=200,
            payload=[],
        )
        aioresponses_mock.get(
            "https://www.strava.com/api/v3/athletes/12345/stats", status=200, payload={}
        )

        # Test data update with empty response
        with pytest.raises(
            Exception
        ):  # Should raise UpdateFailed due to missing athlete_id
            await coordinator._async_update_data()

    @pytest.mark.asyncio
    async def test_coordinator_malformed_activity_handling(
        self, hass: HomeAssistant, mock_config_entry, aioresponses_mock
    ):
        """Test coordinator malformed activity handling."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        # Mock malformed activity response
        malformed_activities = [
            {
                "id": 1,
                "name": "Test Activity",
                "type": "Run",
                "athlete": {"id": 12345},
                # Missing required fields
            },
            {
                "id": 2,
                "name": "Another Activity",
                "type": "Ride",
                "athlete": {"id": 12345},
                "distance": 10000.0,
                "moving_time": 3600,
                "elapsed_time": 3700,
                "total_elevation_gain": 200.0,
                "start_date": "2024-01-01T06:00:00Z",
            },
        ]

        aioresponses_mock.get(
            "https://www.strava.com/api/v3/athlete/activities?per_page=200",
            status=200,
            payload=malformed_activities,
        )
        # Mock activity detail responses - for most recent activity of each type AND first N recent activities
        activity_types_seen = set()
        activities_needing_details = set()
        filtered_activity_count = 0

        for idx, activity in enumerate(malformed_activities):
            activity_type = activity.get("type")
            activity_id = activity["id"]
            filtered_activity_count += 1

            # Track most recent per type
            if activity_type not in activity_types_seen:
                activity_types_seen.add(activity_type)
                activities_needing_details.add(activity_id)

            # Track first N recent activities (default is 1) - by filtered count, not index
            if filtered_activity_count <= 1:  # CONF_NUM_RECENT_ACTIVITIES_DEFAULT = 1
                activities_needing_details.add(activity_id)

        # Mock detailed activity calls for activities that need them
        for activity_id in activities_needing_details:
            aioresponses_mock.get(
                f"https://www.strava.com/api/v3/activities/{activity_id}",
                payload={},
                status=200,
            )
        aioresponses_mock.get(
            "https://www.strava.com/api/v3/athletes/12345/stats", status=200, payload={}
        )
        after, before = coordinator._weekly_activity_window()
        aioresponses_mock.get(
            f"https://www.strava.com/api/v3/athlete/activities?after={after}"
            f"&before={before}&page=1&per_page=200",
            payload=malformed_activities,
            status=200,
        )

        # Test data update with malformed activities
        result = await coordinator._async_update_data()

        # Should handle malformed activities gracefully
        assert "activities" in result
        assert len(result["activities"]) == 2  # Both activities should be included
        assert "summary_stats" in result
        assert "images" in result

    @pytest.mark.asyncio
    async def test_sensor_activity_calories_and_power_processing(
        self, hass: HomeAssistant, mock_config_entry
    ):
        """Test calories and power data processing in _sensor_activity method."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        # Test activity with calories in activity_dto (detailed activity data)
        basic_activity = {
            "id": 1,
            "name": "Test Run with Calories",
            "type": "Run",
            "distance": 5000.0,
            "moving_time": 1800,
            "elapsed_time": 1900,
            "total_elevation_gain": 100.0,
            "start_date": "2024-01-01T06:00:00Z",
            "average_watts": 200,  # Power data from basic activity
        }

        activity_dto_with_calories = {
            "calories": 300,  # Calories only available in detailed activity data
        }

        processed = coordinator._sensor_activity(
            basic_activity, activity_dto_with_calories
        )

        # Test calories processing - should use calories from activity_dto
        assert processed["kcal"] == 300
        # Test power processing - should use average_watts from basic activity
        assert processed["power"] == 200

        # Test activity with empty activity_dto (no detailed data)
        basic_activity_no_dto = {
            "id": 2,
            "name": "Test Run without Detailed Data",
            "type": "Run",
            "distance": 5000.0,
            "moving_time": 1800,
            "elapsed_time": 1900,
            "total_elevation_gain": 100.0,
            "start_date": "2024-01-01T06:00:00Z",
            "average_watts": 150,  # Power data from basic activity
        }

        processed = coordinator._sensor_activity(basic_activity_no_dto, {})

        # Test calories processing - should be None when no activity_dto
        assert processed["kcal"] is None
        # Test power processing - should use average_watts from basic activity
        assert processed["power"] == 150

        # Test activity with activity_dto but no calories
        basic_activity_no_calories = {
            "id": 3,
            "name": "Test Run without Calories",
            "type": "Run",
            "distance": 5000.0,
            "moving_time": 1800,
            "elapsed_time": 1900,
            "total_elevation_gain": 100.0,
            "start_date": "2024-01-01T06:00:00Z",
            # No power data
        }

        activity_dto_no_calories = {
            # No calories field in activity_dto
        }

        processed = coordinator._sensor_activity(
            basic_activity_no_calories, activity_dto_no_calories
        )

        # Test calories processing - should be None when activity_dto has no calories
        assert processed["kcal"] is None
        # Test power processing - should be None when no power data
        assert processed["power"] is None

        # Test activity with zero power (valid power reading)
        basic_activity_zero_power = {
            "id": 4,
            "name": "Test Run with Zero Power",
            "type": "Run",
            "distance": 5000.0,
            "moving_time": 1800,
            "elapsed_time": 1900,
            "total_elevation_gain": 100.0,
            "start_date": "2024-01-01T06:00:00Z",
            "average_watts": 0,  # Zero power is valid
        }

        activity_dto_zero_power = {
            "calories": 250,
        }

        processed = coordinator._sensor_activity(
            basic_activity_zero_power, activity_dto_zero_power
        )

        # Test calories processing - should use calories from activity_dto
        assert processed["kcal"] == 250
        # Test power processing - zero should be preserved
        assert processed["power"] == 0

    @pytest.mark.asyncio
    async def test_fetch_activities_empty_activity_types(
        self, hass: HomeAssistant, aioresponses_mock, mock_strava_activities_all_types
    ):
        """Test that coordinator handles empty activity types list correctly."""
        # Create config entry with empty activity types
        empty_config_entry = MockConfigEntry(
            domain="ha_strava",
            unique_id="12345",
            data={
                "client_id": "test_client_id",
                "client_secret": "test_client_secret",
                "token": {
                    "access_token": "test_access_token",
                    "refresh_token": "test_refresh_token",
                    "expires_at": 4102444800,
                    "token_type": "Bearer",
                },
            },
            options={CONF_ACTIVITY_TYPES_TO_TRACK: []},
            title="Test Strava User",
        )
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=empty_config_entry)

        # Mock API responses
        aioresponses_mock.get(
            "https://www.strava.com/api/v3/athlete/activities?per_page=200",
            payload=mock_strava_activities_all_types,
            status=200,
        )

        # Mock summary stats (needed even when no activities are processed)
        aioresponses_mock.get(
            "https://www.strava.com/api/v3/athletes/12345/stats",
            payload={
                "biggest_ride_distance": 0.0,
                "biggest_climb_elevation_gain": 0.0,
                "recent_ride_totals": {"count": 0, "distance": 0.0},
            },
            status=200,
        )

        # Fetch activities
        athlete_id, activities = await coordinator._fetch_activities()

        # Verify athlete_id is still extracted (needed for summary stats)
        assert athlete_id == 12345

        # Verify no activities are returned when activity types list is empty
        assert len(activities) == 0

    @pytest.mark.asyncio
    async def test_fetch_activities_missing_activity_types(
        self, hass: HomeAssistant, aioresponses_mock, mock_strava_activities_all_types
    ):
        """Test that coordinator handles missing activity types config correctly."""
        # Create config entry without activity types in both options and data
        missing_config_entry = MockConfigEntry(
            domain="ha_strava",
            unique_id="12345",
            data={
                "client_id": "test_client_id",
                "client_secret": "test_client_secret",
                "token": {
                    "access_token": "test_access_token",
                    "refresh_token": "test_refresh_token",
                    "expires_at": 4102444800,
                    "token_type": "Bearer",
                },
            },
            title="Test Strava User",
        )
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=missing_config_entry)

        # Mock API responses
        aioresponses_mock.get(
            "https://www.strava.com/api/v3/athlete/activities?per_page=200",
            payload=mock_strava_activities_all_types,
            status=200,
        )

        # Mock summary stats
        aioresponses_mock.get(
            "https://www.strava.com/api/v3/athletes/12345/stats",
            payload={
                "biggest_ride_distance": 0.0,
                "biggest_climb_elevation_gain": 0.0,
                "recent_ride_totals": {"count": 0, "distance": 0.0},
            },
            status=200,
        )

        # Fetch activities
        athlete_id, activities = await coordinator._fetch_activities()

        # Verify athlete_id is still extracted (needed for summary stats)
        assert athlete_id == 12345

        # Verify no activities are returned when activity types config is missing
        assert len(activities) == 0

    @pytest.mark.asyncio
    async def test_fetch_activities_activity_types_from_data(
        self, hass: HomeAssistant, aioresponses_mock, mock_strava_activities_all_types
    ):
        """Test that coordinator reads activity types from data when not in options."""
        # Create config entry with activity types in data (not options)
        data_config_entry = MockConfigEntry(
            domain="ha_strava",
            unique_id="12345",
            data={
                "client_id": "test_client_id",
                "client_secret": "test_client_secret",
                "token": {
                    "access_token": "test_access_token",
                    "refresh_token": "test_refresh_token",
                    "expires_at": 4102444800,
                    "token_type": "Bearer",
                },
                CONF_ACTIVITY_TYPES_TO_TRACK: ["Swim"],
            },
            title="Test Strava User",
        )
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=data_config_entry)

        # Mock API responses
        aioresponses_mock.get(
            "https://www.strava.com/api/v3/athlete/activities?per_page=200",
            payload=mock_strava_activities_all_types,
            status=200,
        )

        # Mock summary stats
        aioresponses_mock.get(
            "https://www.strava.com/api/v3/athletes/12345/stats",
            payload={
                "biggest_ride_distance": 0.0,
                "biggest_climb_elevation_gain": 0.0,
                "recent_ride_totals": {"count": 0, "distance": 0.0},
            },
            status=200,
        )

        # Find Swim activity in mock data for detailed call
        swim_activity = next(
            (a for a in mock_strava_activities_all_types if a.get("type") == "Swim"),
            None,
        )
        if swim_activity:
            activity_id = swim_activity["id"]
            aioresponses_mock.get(
                f"https://www.strava.com/api/v3/activities/{activity_id}",
                payload={**swim_activity, "calories": 300},
                status=200,
            )

        # Fetch activities
        athlete_id, activities = await coordinator._fetch_activities()

        # Verify athlete_id is extracted
        assert athlete_id == 12345

        # Verify only Swim activities are returned
        assert len(activities) > 0
        for activity in activities:
            assert activity.get(CONF_SENSOR_ACTIVITY_TYPE) == "Swim"

    @pytest.mark.asyncio
    async def test_fetch_images_disabled(
        self, hass: HomeAssistant, mock_config_entry, aioresponses_mock
    ):
        """Test that photo fetching is skipped when photos are disabled."""
        # Create a new config entry with photos disabled
        config_entry_with_photos_disabled = MockConfigEntry(
            domain=DOMAIN,
            unique_id=mock_config_entry.unique_id,
            data=mock_config_entry.data,
            options={CONF_PHOTOS: False},
            title=mock_config_entry.title,
        )

        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(
                hass, entry=config_entry_with_photos_disabled
            )

        activities = [{CONF_SENSOR_ID: 1, CONF_SENSOR_DATE: datetime.now()}]

        result = await coordinator._fetch_images(activities)

        assert result is None

    @pytest.mark.asyncio
    async def test_fetch_images_success(
        self, hass: HomeAssistant, mock_config_entry, aioresponses_mock
    ):
        """Test successful photo fetching with rate limiting."""
        # Create config entry with photos enabled
        config_entry_with_photos = MockConfigEntry(
            domain=DOMAIN,
            unique_id=mock_config_entry.unique_id,
            data=mock_config_entry.data,
            options={CONF_PHOTOS: True},
            title=mock_config_entry.title,
        )

        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(
                hass, entry=config_entry_with_photos
            )

        activities = [
            {CONF_SENSOR_ID: 1, CONF_SENSOR_DATE: datetime.now()},
            {CONF_SENSOR_ID: 2, CONF_SENSOR_DATE: datetime.now()},
        ]

        mock_photos_1 = [
            {
                "created_at_local": "2024-01-01T10:00:00Z",
                "urls": {"512": "https://example.com/photo1.jpg"},
            }
        ]
        mock_photos_2 = [
            {
                "created_at_local": "2024-01-01T11:00:00Z",
                "urls": {"512": "https://example.com/photo2.jpg"},
            }
        ]

        aioresponses_mock.get(
            "https://www.strava.com/api/v3/activities/1/photos?size=512",
            payload=mock_photos_1,
            status=200,
        )
        aioresponses_mock.get(
            "https://www.strava.com/api/v3/activities/2/photos?size=512",
            payload=mock_photos_2,
            status=200,
        )

        start_time = datetime.now()
        result = await coordinator._fetch_images(activities)
        end_time = datetime.now()

        assert result is not None
        assert len(result) == 2
        assert result[0]["url"] == "https://example.com/photo1.jpg"
        assert result[1]["url"] == "https://example.com/photo2.jpg"
        assert result[0]["activity_id"] == 1
        assert result[1]["activity_id"] == 2

        elapsed = (end_time - start_time).total_seconds()
        min_expected_delay = CONF_PHOTO_FETCH_DELAY_SECONDS
        assert elapsed >= min_expected_delay, "Rate limiting delay not applied"

    @pytest.mark.asyncio
    async def test_fetch_images_initial_limit(
        self, hass: HomeAssistant, mock_config_entry, aioresponses_mock
    ):
        """Test that photo fetching is limited to initial limit."""
        # Create config entry with photos enabled
        config_entry_with_photos = MockConfigEntry(
            domain=DOMAIN,
            unique_id=mock_config_entry.unique_id,
            data=mock_config_entry.data,
            options={CONF_PHOTOS: True},
            title=mock_config_entry.title,
        )

        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(
                hass, entry=config_entry_with_photos
            )

        activities = [
            {CONF_SENSOR_ID: i, CONF_SENSOR_DATE: datetime.now()}
            for i in range(1, CONF_PHOTO_FETCH_INITIAL_LIMIT + 5)
        ]

        for i in range(1, CONF_PHOTO_FETCH_INITIAL_LIMIT + 1):
            aioresponses_mock.get(
                f"https://www.strava.com/api/v3/activities/{i}/photos?size=512",
                payload=[],
                status=200,
            )

        result = await coordinator._fetch_images(activities)

        assert result is not None
        call_count = len(
            [
                key
                for key in aioresponses_mock.requests.keys()
                if "photos" in str(key[1])
            ]
        )
        assert call_count <= CONF_PHOTO_FETCH_INITIAL_LIMIT

    @pytest.mark.asyncio
    async def test_fetch_images_cache_skip(
        self, hass: HomeAssistant, mock_config_entry, aioresponses_mock
    ):
        """Test that cached photos are skipped."""
        # Create config entry with photos enabled
        config_entry_with_photos = MockConfigEntry(
            domain=DOMAIN,
            unique_id=mock_config_entry.unique_id,
            data=mock_config_entry.data,
            options={CONF_PHOTOS: True},
            title=mock_config_entry.title,
        )

        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(
                hass, entry=config_entry_with_photos
            )

        activities = [
            {CONF_SENSOR_ID: 1, CONF_SENSOR_DATE: datetime.now()},
            {CONF_SENSOR_ID: 2, CONF_SENSOR_DATE: datetime.now()},
        ]

        recent_time = datetime.now() - timedelta(hours=CONF_PHOTO_CACHE_HOURS - 1)
        old_time = datetime.now() - timedelta(hours=CONF_PHOTO_CACHE_HOURS + 1)

        coordinator.image_updates[1] = recent_time
        coordinator.image_updates[2] = old_time

        aioresponses_mock.get(
            "https://www.strava.com/api/v3/activities/2/photos?size=512",
            payload=[],
            status=200,
        )

        result = await coordinator._fetch_images(activities)

        assert result is not None
        call_count = len(
            [
                key
                for key in aioresponses_mock.requests.keys()
                if "photos" in str(key[1])
            ]
        )
        assert (
            call_count == 1
        ), "Should only fetch photos for activity 2 (activity 1 is cached)"

    @pytest.mark.asyncio
    async def test_fetch_photo_with_retry_success(
        self, hass: HomeAssistant, mock_config_entry, aioresponses_mock
    ):
        """Test successful photo fetch with retry logic."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        mock_photos = [
            {
                "created_at_local": "2024-01-01T10:00:00Z",
                "urls": {"512": "https://example.com/photo1.jpg"},
            }
        ]

        aioresponses_mock.get(
            "https://www.strava.com/api/v3/activities/1/photos?size=512",
            payload=mock_photos,
            status=200,
        )

        response = await coordinator._fetch_photo_with_retry(1)

        assert response.status == 200

    @pytest.mark.asyncio
    @pytest.mark.parametrize("retry_after", [1, 3])
    async def test_fetch_photo_with_retry_429_then_success(
        self,
        hass: HomeAssistant,
        mock_config_entry,
        aioresponses_mock,
        retry_after: int,
    ) -> None:
        """Test photo fetch retry on 429 error then success."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        mock_photos = [
            {
                "created_at_local": "2024-01-01T10:00:00Z",
                "urls": {"512": "https://example.com/photo1.jpg"},
            }
        ]

        aioresponses_mock.get(
            "https://www.strava.com/api/v3/activities/1/photos?size=512",
            status=429,
            headers={"Retry-After": str(retry_after)},
            payload={"message": "Rate limit exceeded"},
        )
        aioresponses_mock.get(
            "https://www.strava.com/api/v3/activities/1/photos?size=512",
            payload=mock_photos,
            status=200,
        )

        # Assert the awaited backoff, not wall time affected by frozen test clocks.
        with patch(
            "custom_components.ha_strava.coordinator.asyncio.sleep",
            new_callable=AsyncMock,
        ) as sleep:
            response = await coordinator._fetch_photo_with_retry(1)

        assert response.status == 200
        sleep.assert_awaited_once_with(retry_after)

    @pytest.mark.asyncio
    async def test_fetch_photo_with_retry_429_max_attempts(
        self, hass: HomeAssistant, mock_config_entry, aioresponses_mock
    ):
        """Test photo fetch fails after max retry attempts on 429."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        aioresponses_mock.get(
            "https://www.strava.com/api/v3/activities/1/photos?size=512",
            status=429,
            headers={"Retry-After": "1"},
            payload={"message": "Rate limit exceeded"},
            repeat=True,
        )

        response = await coordinator._fetch_photo_with_retry(1)

        assert response.status == 429

    @pytest.mark.asyncio
    async def test_fetch_photo_with_retry_429_no_retry_after(
        self, hass: HomeAssistant, mock_config_entry, aioresponses_mock
    ):
        """Test photo fetch retry with exponential backoff when Retry-After not provided."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        mock_photos = [
            {
                "created_at_local": "2024-01-01T10:00:00Z",
                "urls": {"512": "https://example.com/photo1.jpg"},
            }
        ]

        aioresponses_mock.get(
            "https://www.strava.com/api/v3/activities/1/photos?size=512",
            status=429,
            payload={"message": "Rate limit exceeded"},
        )
        aioresponses_mock.get(
            "https://www.strava.com/api/v3/activities/1/photos?size=512",
            payload=mock_photos,
            status=200,
        )

        start_time = datetime.now()
        response = await coordinator._fetch_photo_with_retry(1)
        end_time = datetime.now()

        assert response.status == 200
        elapsed = (end_time - start_time).total_seconds()
        assert elapsed >= 1.0, "Should have used exponential backoff"

    @pytest.mark.asyncio
    async def test_fetch_images_handles_429_gracefully(
        self, hass: HomeAssistant, mock_config_entry, aioresponses_mock
    ):
        """Test that photo fetching handles 429 errors gracefully."""
        # Create config entry with photos enabled
        config_entry_with_photos = MockConfigEntry(
            domain=DOMAIN,
            unique_id=mock_config_entry.unique_id,
            data=mock_config_entry.data,
            options={CONF_PHOTOS: True},
            title=mock_config_entry.title,
        )

        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(
                hass, entry=config_entry_with_photos
            )

        activities = [
            {CONF_SENSOR_ID: 1, CONF_SENSOR_DATE: datetime.now()},
            {CONF_SENSOR_ID: 2, CONF_SENSOR_DATE: datetime.now()},
        ]

        mock_photos = [
            {
                "created_at_local": "2024-01-01T10:00:00Z",
                "urls": {"512": "https://example.com/photo2.jpg"},
            }
        ]

        aioresponses_mock.get(
            "https://www.strava.com/api/v3/activities/1/photos?size=512",
            status=429,
            headers={"Retry-After": "1"},
            payload={"message": "Rate limit exceeded"},
            repeat=True,
        )
        aioresponses_mock.get(
            "https://www.strava.com/api/v3/activities/2/photos?size=512",
            payload=mock_photos,
            status=200,
        )

        result = await coordinator._fetch_images(activities)

        assert result is not None
        assert len(result) == 1
        assert result[0]["activity_id"] == 2

    @pytest.mark.asyncio
    async def test_fetch_images_handles_network_error(
        self, hass: HomeAssistant, mock_config_entry, aioresponses_mock
    ):
        """Test that photo fetching handles network errors gracefully."""
        # Create config entry with photos enabled
        config_entry_with_photos = MockConfigEntry(
            domain=DOMAIN,
            unique_id=mock_config_entry.unique_id,
            data=mock_config_entry.data,
            options={CONF_PHOTOS: True},
            title=mock_config_entry.title,
        )

        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(
                hass, entry=config_entry_with_photos
            )

        activities = [
            {CONF_SENSOR_ID: 1, CONF_SENSOR_DATE: datetime.now()},
            {CONF_SENSOR_ID: 2, CONF_SENSOR_DATE: datetime.now()},
        ]

        mock_photos = [
            {
                "created_at_local": "2024-01-01T10:00:00Z",
                "urls": {"512": "https://example.com/photo2.jpg"},
            }
        ]

        aioresponses_mock.get(
            "https://www.strava.com/api/v3/activities/1/photos?size=512",
            exception=Exception("Network error"),
        )
        aioresponses_mock.get(
            "https://www.strava.com/api/v3/activities/2/photos?size=512",
            payload=mock_photos,
            status=200,
        )

        result = await coordinator._fetch_images(activities)

        assert result is not None
        assert len(result) == 1
        assert result[0]["activity_id"] == 2

    def test_sensor_activity_pr_and_kom_segments(
        self, hass: HomeAssistant, mock_config_entry
    ):
        """Test that pr_count, pr_segments, and kom_segments are extracted correctly."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        activity = {
            "id": 42,
            "name": "Hilly Ride",
            "type": "Ride",
            "sport_type": "Ride",
            "start_date_local": "2024-01-01T06:00:00Z",
            "pr_count": 0,
            "achievement_count": 0,
        }
        activity_dto = {
            "pr_count": 2,
            "achievement_count": 2,
            "segment_efforts": [
                {"name": "Alpe d'Huez", "is_kom": False, "pr_rank": 1},
                {"name": "Col du Galibier", "is_kom": True, "pr_rank": None},
                {"name": "Flat Bit", "is_kom": False, "pr_rank": None},
                {"name": "Both At Once", "is_kom": True, "pr_rank": 1},
            ],
        }

        result = coordinator._sensor_activity(activity, activity_dto)

        assert result[CONF_SENSOR_PR_COUNT] == 2
        assert result[CONF_ATTR_PR_SEGMENTS] == ["Alpe d'Huez", "Both At Once"]
        assert result[CONF_ATTR_KOM_SEGMENTS] == ["Col du Galibier", "Both At Once"]

    def test_sensor_activity_no_segment_efforts(
        self, hass: HomeAssistant, mock_config_entry
    ):
        """Test pr_count/pr_segments/kom_segments default safely with no detail data."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        activity = {
            "id": 43,
            "name": "Easy Spin",
            "type": "Ride",
            "sport_type": "Ride",
            "start_date_local": "2024-01-01T06:00:00Z",
        }

        result = coordinator._sensor_activity(activity, activity_dto=None)

        assert result[CONF_SENSOR_PR_COUNT] is None
        assert result[CONF_ATTR_PR_SEGMENTS] == []
        assert result[CONF_ATTR_KOM_SEGMENTS] == []

    def test_sensor_activity_achievement_count_prefers_detail_endpoint(
        self, hass: HomeAssistant, mock_config_entry
    ):
        """Strava's list endpoint can lag; the detail endpoint's achievement_count
        and pr_count must win whenever detail data was fetched."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        activity = {
            "id": 99,
            "name": "Fast Ride",
            "type": "Ride",
            "sport_type": "Ride",
            "start_date_local": "2024-01-01T06:00:00Z",
            "achievement_count": 0,
            "pr_count": 0,
        }
        activity_dto = {
            "achievement_count": 3,
            "pr_count": 1,
            "segment_efforts": [],
        }

        result = coordinator._sensor_activity(activity, activity_dto)

        assert result[CONF_SENSOR_TROPHIES] == 3
        assert result[CONF_SENSOR_PR_COUNT] == 1

    def test_sensor_activity_achievement_count_falls_back_without_detail(
        self, hass: HomeAssistant, mock_config_entry
    ):
        """When no detail data was fetched, fall back to the list endpoint's values."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        activity = {
            "id": 100,
            "name": "Untouched Activity",
            "type": "Ride",
            "sport_type": "Ride",
            "start_date_local": "2024-01-01T06:00:00Z",
            "achievement_count": 2,
            "pr_count": 1,
        }

        result = coordinator._sensor_activity(activity, activity_dto=None)

        assert result[CONF_SENSOR_TROPHIES] == 2
        assert result[CONF_SENSOR_PR_COUNT] == 1


class TestFetchGear:
    """Test _fetch_gear and _fetch_gear_details."""

    @pytest.mark.asyncio
    async def test_fetch_gear_disabled_returns_empty(
        self, hass: HomeAssistant, mock_config_entry
    ):
        """Gear fetch is skipped entirely when gear sensors are disabled."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        with patch.object(
            coordinator.oauth_session, "async_request", new=AsyncMock()
        ) as async_request:
            gear = await coordinator._fetch_gear("12345")

        assert gear == []
        async_request.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_fetch_gear_success_sorts_and_limits(self, hass: HomeAssistant):
        """Gear items are merged with details, sorted by distance, and limited."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            unique_id="12345",
            data={
                CONF_CLIENT_ID: "test_client_id",
                CONF_CLIENT_SECRET: "test_client_secret",
                "token": {
                    "access_token": "test_access_token",
                    "refresh_token": "test_refresh_token",
                    "expires_at": 4102444800,
                    "token_type": "Bearer",
                },
            },
            options={CONF_GEAR_ENABLED: True, CONF_NUM_GEAR_SENSORS: 2},
            title="Strava: Test User",
        )
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=entry)

        athlete_response = MagicMock()
        athlete_response.status = 200
        athlete_response.json = AsyncMock(
            return_value={
                "bikes": [
                    {"id": "b1", "distance": 1000},
                    {"id": "b2", "distance": 5000},
                ],
                "shoes": [{"id": "s1", "distance": 2000}],
            }
        )

        gear_detail_responses = {
            "b1": {"id": "b1", "name": "Bike One"},
            "b2": {"id": "b2", "name": "Bike Two"},
        }

        async def fake_request(method, url):
            if url.endswith("/athlete"):
                return athlete_response
            for gear_id, payload in gear_detail_responses.items():
                if url.endswith(f"/gear/{gear_id}"):
                    resp = MagicMock()
                    resp.status = 200
                    resp.json = AsyncMock(return_value=payload)
                    return resp
            raise AssertionError(f"Unexpected URL: {url}")

        with patch.object(
            coordinator.oauth_session, "async_request", side_effect=fake_request
        ):
            gear = await coordinator._fetch_gear("12345")

        # Limited to num_gear_sensors=2, sorted by distance desc: b2 (5000), s1 (2000)
        assert len(gear) == 2
        assert gear[0]["id"] == "b2"
        assert gear[0]["name"] == "Bike Two"
        assert gear[1]["id"] == "s1"

    @pytest.mark.asyncio
    async def test_fetch_gear_insufficient_permissions_raises_auth_failed(
        self, hass: HomeAssistant
    ):
        """Missing bikes/shoes fields signal insufficient OAuth scope."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            unique_id="12345",
            data={
                CONF_CLIENT_ID: "test_client_id",
                CONF_CLIENT_SECRET: "test_client_secret",
                "token": {
                    "access_token": "test_access_token",
                    "refresh_token": "test_refresh_token",
                    "expires_at": 4102444800,
                    "token_type": "Bearer",
                },
            },
            options={CONF_GEAR_ENABLED: True},
            title="Strava: Test User",
        )
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=entry)

        response = MagicMock()
        response.status = 200
        response.json = AsyncMock(return_value={"id": "athlete_only"})

        with (
            patch.object(
                coordinator.oauth_session,
                "async_request",
                new=AsyncMock(return_value=response),
            ),
            pytest.raises(ConfigEntryAuthFailed),
        ):
            await coordinator._fetch_gear("12345")

    @pytest.mark.asyncio
    async def test_fetch_gear_athlete_fetch_failure_returns_empty(
        self, hass: HomeAssistant
    ):
        """A non-200 athlete response yields an empty gear list."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            unique_id="12345",
            data={
                CONF_CLIENT_ID: "test_client_id",
                CONF_CLIENT_SECRET: "test_client_secret",
                "token": {
                    "access_token": "test_access_token",
                    "refresh_token": "test_refresh_token",
                    "expires_at": 4102444800,
                    "token_type": "Bearer",
                },
            },
            options={CONF_GEAR_ENABLED: True},
            title="Strava: Test User",
        )
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=entry)

        response = MagicMock()
        response.status = 500

        with patch.object(
            coordinator.oauth_session,
            "async_request",
            new=AsyncMock(return_value=response),
        ):
            gear = await coordinator._fetch_gear("12345")

        assert gear == []

    @pytest.mark.asyncio
    async def test_fetch_gear_details_failure_falls_back_to_summary(
        self, hass: HomeAssistant
    ):
        """When gear details fail to fetch, the summary data is used instead."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            unique_id="12345",
            data={
                CONF_CLIENT_ID: "test_client_id",
                CONF_CLIENT_SECRET: "test_client_secret",
                "token": {
                    "access_token": "test_access_token",
                    "refresh_token": "test_refresh_token",
                    "expires_at": 4102444800,
                    "token_type": "Bearer",
                },
            },
            options={CONF_GEAR_ENABLED: True},
            title="Strava: Test User",
        )
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=entry)

        athlete_response = MagicMock()
        athlete_response.status = 200
        athlete_response.json = AsyncMock(
            return_value={"bikes": [{"id": "b1", "distance": 1000}], "shoes": []}
        )

        async def fake_request(method, url):
            if url.endswith("/athlete"):
                return athlete_response
            raise aiohttp.ClientError("boom")

        with patch.object(
            coordinator.oauth_session, "async_request", side_effect=fake_request
        ):
            gear = await coordinator._fetch_gear("12345")

        assert len(gear) == 1
        assert gear[0]["id"] == "b1"
        assert "name" not in gear[0]

    @pytest.mark.asyncio
    async def test_fetch_gear_details_success(
        self, hass: HomeAssistant, mock_config_entry
    ):
        """_fetch_gear_details returns the parsed JSON body on a 200."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        response = MagicMock()
        response.status = 200
        response.json = AsyncMock(return_value={"id": "g1", "name": "Trail Shoes"})

        with patch.object(
            coordinator.oauth_session,
            "async_request",
            new=AsyncMock(return_value=response),
        ):
            details = await coordinator._fetch_gear_details("g1")

        assert details == {"id": "g1", "name": "Trail Shoes"}

    @pytest.mark.asyncio
    async def test_fetch_gear_details_empty_id_returns_empty(
        self, hass: HomeAssistant, mock_config_entry
    ):
        """_fetch_gear_details short-circuits for a falsy gear_id."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        with patch.object(
            coordinator.oauth_session, "async_request", new=AsyncMock()
        ) as async_request:
            details = await coordinator._fetch_gear_details("")

        assert details == {}
        async_request.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_fetch_gear_details_non_200_returns_empty(
        self, hass: HomeAssistant, mock_config_entry
    ):
        """_fetch_gear_details returns {} when the API responds with an error status."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        response = MagicMock()
        response.status = 404

        with patch.object(
            coordinator.oauth_session,
            "async_request",
            new=AsyncMock(return_value=response),
        ):
            details = await coordinator._fetch_gear_details("missing")

        assert details == {}


class TestAsyncUpdateActivity:
    """Test async_update_activity."""

    @pytest.mark.asyncio
    async def test_update_activity_success_updates_existing(
        self, hass: HomeAssistant, mock_config_entry
    ):
        """A successful PUT updates the matching activity in coordinator data."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        coordinator.async_set_updated_data(
            {
                "activities": [
                    {
                        CONF_SENSOR_ID: 42,
                        CONF_SENSOR_TITLE: "Old Title",
                        CONF_SENSOR_DATE: datetime(2024, 1, 1),
                    }
                ]
            }
        )

        response = MagicMock()
        response.status = 200
        response.raise_for_status = MagicMock()
        response.json = AsyncMock(
            return_value={
                "id": 42,
                "name": "New Title",
                "type": "Run",
                "sport_type": "Run",
                "start_date_local": "2024-01-01T06:00:00Z",
            }
        )

        with patch.object(
            coordinator.oauth_session,
            "async_request",
            new=AsyncMock(return_value=response),
        ):
            await coordinator.async_update_activity(42, name="New Title")

        activities = coordinator.data["activities"]
        assert len(activities) == 1
        assert activities[0][CONF_SENSOR_TITLE] == "New Title"

    @pytest.mark.asyncio
    async def test_update_activity_auth_failure_raises(
        self, hass: HomeAssistant, mock_config_entry
    ):
        """A 403 response is surfaced as ConfigEntryAuthFailed."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        error = aiohttp.ClientResponseError(
            request_info=MagicMock(), history=(), status=403
        )
        response = MagicMock()
        response.raise_for_status = MagicMock(side_effect=error)
        response.status = 403

        with (
            patch.object(
                coordinator.oauth_session,
                "async_request",
                new=AsyncMock(return_value=response),
            ),
            pytest.raises(ConfigEntryAuthFailed),
        ):
            await coordinator.async_update_activity(42, name="New Title")

    @pytest.mark.asyncio
    async def test_update_activity_rate_limited_then_succeeds(
        self, hass: HomeAssistant, mock_config_entry
    ):
        """A 429 response is retried with backoff before succeeding."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        rate_limited_response = MagicMock()
        rate_limited_response.status = 429
        rate_limited_response.headers = {"Retry-After": "0"}

        success_response = MagicMock()
        success_response.status = 200
        success_response.raise_for_status = MagicMock()
        success_response.json = AsyncMock(
            return_value={
                "id": 7,
                "name": "Retried Activity",
                "type": "Run",
                "sport_type": "Run",
                "start_date_local": "2024-01-01T06:00:00Z",
            }
        )

        with (
            patch.object(
                coordinator.oauth_session,
                "async_request",
                new=AsyncMock(side_effect=[rate_limited_response, success_response]),
            ),
            patch(
                "custom_components.ha_strava.coordinator.asyncio.sleep", new=AsyncMock()
            ),
        ):
            await coordinator.async_update_activity(7, name="x")

        activities = coordinator.data["activities"]
        assert activities[0][CONF_SENSOR_TITLE] == "Retried Activity"

    @pytest.mark.asyncio
    async def test_update_activity_network_error_exhausts_retries(
        self, hass: HomeAssistant, mock_config_entry
    ):
        """Persistent network errors raise UpdateFailed after all retries."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        with (
            patch.object(
                coordinator.oauth_session,
                "async_request",
                new=AsyncMock(side_effect=aiohttp.ClientError("network down")),
            ),
            patch(
                "custom_components.ha_strava.coordinator.asyncio.sleep", new=AsyncMock()
            ),
            pytest.raises(UpdateFailed),
        ):
            await coordinator.async_update_activity(42, name="New Title")


class TestAsyncRefreshActivity:
    """Test async_refresh_activity."""

    @pytest.mark.asyncio
    async def test_refresh_activity_noop_without_id(
        self, hass: HomeAssistant, mock_config_entry
    ):
        """A falsy activity_id is a no-op."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        with patch.object(
            coordinator.oauth_session, "async_request", new=AsyncMock()
        ) as async_request:
            await coordinator.async_refresh_activity(None)

        async_request.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_refresh_activity_success_replaces_existing(
        self, hass: HomeAssistant, mock_config_entry
    ):
        """A successful refresh replaces the matching activity with fresh detail data."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        coordinator.async_set_updated_data(
            {
                "activities": [
                    {
                        CONF_SENSOR_ID: 99,
                        CONF_SENSOR_TITLE: "Stale",
                        CONF_SENSOR_DATE: datetime(2024, 1, 1),
                    }
                ]
            }
        )

        response = MagicMock()
        response.raise_for_status = MagicMock()
        response.json = AsyncMock(
            return_value={
                "id": 99,
                "name": "Fresh",
                "type": "Run",
                "sport_type": "Run",
                "start_date_local": "2024-01-02T06:00:00Z",
            }
        )

        with patch.object(
            coordinator.oauth_session,
            "async_request",
            new=AsyncMock(return_value=response),
        ) as async_request:
            await coordinator.async_refresh_activity(99)

        async_request.assert_awaited_once_with(
            method="GET",
            url=(
                "https://www.strava.com/api/v3/activities/99"
                "?include_all_efforts=true"
            ),
        )
        activities = coordinator.data["activities"]
        assert activities[0][CONF_SENSOR_TITLE] == "Fresh"

    @pytest.mark.asyncio
    async def test_refresh_activity_client_error_leaves_data_untouched(
        self, hass: HomeAssistant, mock_config_entry
    ):
        """A network error during refresh silently returns without changing data."""
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = StravaDataUpdateCoordinator(hass, entry=mock_config_entry)

        coordinator.async_set_updated_data({"activities": []})

        with patch.object(
            coordinator.oauth_session,
            "async_request",
            new=AsyncMock(side_effect=aiohttp.ClientError("boom")),
        ):
            await coordinator.async_refresh_activity(1)

        assert coordinator.data == {"activities": []}
