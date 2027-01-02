"""Data update coordinator for the Strava Home Assistant integration."""

import asyncio
import json
import logging
from datetime import datetime as dt
from datetime import timedelta, timezone
from typing import Any, Tuple
from zoneinfo import ZoneInfo

import aiohttp
from homeassistant.const import CONF_CLIENT_ID, CONF_CLIENT_SECRET
from homeassistant.core import CALLBACK_TYPE, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    OAuth2TokenRequestReauthError,
)
from homeassistant.helpers import config_entry_oauth2_flow
from homeassistant.helpers.event import async_call_later, async_track_point_in_time
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CONF_ACTIVITY_TYPE_OTHER,
    CONF_ACTIVITY_TYPES_TO_TRACK,
    CONF_API_RETRY_BASE_DELAY_SECONDS,
    CONF_API_RETRY_MAX_ATTEMPTS,
    CONF_ATTR_COMMUTE,
    CONF_ATTR_END_LATLONG,
    CONF_ATTR_KOM_SEGMENTS,
    CONF_ATTR_POLYLINE,
    CONF_ATTR_PR_SEGMENTS,
    CONF_ATTR_PRIVATE,
    CONF_ATTR_SPORT_TYPE,
    CONF_ATTR_START_LATLONG,
    CONF_GEAR_ENABLED,
    CONF_GEAR_SORT,
    CONF_GEAR_SORT_DEFAULT,
    CONF_NUM_GEAR_SENSORS,
    CONF_NUM_GEAR_SENSORS_DEFAULT,
    CONF_NUM_RECENT_ACTIVITIES,
    CONF_NUM_RECENT_ACTIVITIES_DEFAULT,
    CONF_PHOTO_CACHE_HOURS,
    CONF_PHOTO_FETCH_DELAY_SECONDS,
    CONF_PHOTO_FETCH_INITIAL_LIMIT,
    CONF_PHOTOS,
    CONF_SENSOR_ACTIVITY_TYPE,
    CONF_SENSOR_CADENCE_AVG,
    CONF_SENSOR_CALORIES,
    CONF_SENSOR_CITY,
    CONF_SENSOR_DATE,
    CONF_SENSOR_DEVICE_MANUFACTURER,
    CONF_SENSOR_DEVICE_NAME,
    CONF_SENSOR_DEVICE_TYPE,
    CONF_SENSOR_DISTANCE,
    CONF_SENSOR_ELAPSED_TIME,
    CONF_SENSOR_ELEVATION,
    CONF_SENSOR_GEAR_BRAND,
    CONF_SENSOR_GEAR_DESCRIPTION,
    CONF_SENSOR_GEAR_DISTANCE,
    CONF_SENSOR_GEAR_FRAME_TYPE,
    CONF_SENSOR_GEAR_ID,
    CONF_SENSOR_GEAR_MODEL,
    CONF_SENSOR_GEAR_NAME,
    CONF_SENSOR_GEAR_PRIMARY,
    CONF_SENSOR_HEART_RATE_AVG,
    CONF_SENSOR_HEART_RATE_MAX,
    CONF_SENSOR_ID,
    CONF_SENSOR_KUDOS,
    CONF_SENSOR_MOVING_TIME,
    CONF_SENSOR_POWER,
    CONF_SENSOR_PR_COUNT,
    CONF_SENSOR_TITLE,
    CONF_SENSOR_TROPHIES,
    CONF_UPDATE_RETRY_BASE_SECONDS,
    CONF_UPDATE_RETRY_MAX_ATTEMPTS,
    CONFIG_IMG_SIZE,
    DOMAIN,
    GEAR_SORT_RECENT,
    OAUTH2_AUTHORIZE,
    OAUTH2_TOKEN,
    SUPPORTED_ACTIVITY_TYPES,
    WEEKLY_ACTIVITIES_MAX_PAGES,
    WEEKLY_ACTIVITIES_PER_PAGE,
    WEEKLY_SPORT_TYPE_TO_CATEGORY,
    WEEKLY_SUMMARY_ACTIVITY_TYPES,
    normalize_activity_type,
)

_LOGGER = logging.getLogger(__name__)

_PHOTOS_URL_TEMPLATE = (
    f"https://www.strava.com/api/v3/activities/%s/photos?size={CONFIG_IMG_SIZE}"
)
_STATS_URL_TEMPLATE = "https://www.strava.com/api/v3/athletes/%s/stats"


class StravaDataUpdateCoordinator(DataUpdateCoordinator):
    """Managing fetching data from the Strava API for a single user.

    This coordinator only polls during initialization. All subsequent updates
    are triggered by Strava webhooks to respect API rate limits.
    """

    def __init__(self, hass, *, entry):
        """Initialize the coordinator."""
        self.hass = hass
        self.entry = entry
        self.oauth_session = config_entry_oauth2_flow.OAuth2Session(
            hass,
            entry,
            config_entry_oauth2_flow.LocalOAuth2Implementation(
                hass,
                DOMAIN,
                entry.data[CONF_CLIENT_ID],
                entry.data[CONF_CLIENT_SECRET],
                OAUTH2_AUTHORIZE,
                OAUTH2_TOKEN,
            ),
        )
        self.image_updates = {}
        # Token known to the update listener, set once the entry is loaded
        self.last_token: dict | None = None
        # gear_id -> start_date of the newest activity using it (see _record_gear_last_used)
        self._gear_last_used: dict[str, str] = {}
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=None,  # Disable automatic polling - use webhooks only
        )
        self._week_rollover_unsub: CALLBACK_TYPE | None = None
        entry.async_on_unload(self._cancel_week_rollover_refresh)
        self._retry_count = 0
        self._retry_unsub: CALLBACK_TYPE | None = None
        entry.async_on_unload(self._cancel_retry)

    async def _async_update_data(self):
        """Fetch data from the Strava API.

        This method is called:
        1. During initial setup (async_config_entry_first_refresh)
        2. When manually triggered by webhook updates
        """
        try:
            await self.oauth_session.async_ensure_token_valid()

            athlete_id, activities = await self._fetch_activities()
            raw_summary_stats = await self._fetch_summary_stats(athlete_id)
            summary_stats = self._sensor_summary_stats(raw_summary_stats)
            summary_stats.update(await self._fetch_weekly_totals())
            images = await self._fetch_images(activities)
            gear = await self._fetch_gear(athlete_id)

            self._cancel_retry()
            self._retry_count = 0
            return {
                "activities": activities,
                "summary_stats": summary_stats,
                "images": images,
                "gear": gear,
            }
        except (aiohttp.ClientError, TimeoutError, UpdateFailed) as err:
            # Nothing polls, so without a retry the data would stay old until the next
            # webhook. Home Assistant itself retries when this fails during setup, and
            # a rejected refresh token needs the user to sign in again.
            if self.data is not None and not isinstance(
                err, OAuth2TokenRequestReauthError
            ):
                self._schedule_retry()
            if not isinstance(err, aiohttp.ClientError):
                raise
            _LOGGER.error(f"Error communicating with API: {err}")
            raise UpdateFailed(f"Error communicating with API: {err}") from err

    @callback
    def _cancel_retry(self) -> None:
        """Cancel the pending retry of a failed update, if any."""
        if self._retry_unsub is not None:
            self._retry_unsub()
            self._retry_unsub = None

    @callback
    def _schedule_retry(self) -> None:
        """Retry a failed update, waiting twice as long each time."""
        # A waiting retry is kept, so that failing webhooks do not postpone it. Nothing
        # is scheduled if the entry was unloaded while the update was still running.
        if self._shutdown_requested or self._retry_unsub is not None:
            return
        if self._retry_count >= CONF_UPDATE_RETRY_MAX_ATTEMPTS:
            _LOGGER.warning(
                "Update still failing after %s retries, waiting for the next webhook",
                CONF_UPDATE_RETRY_MAX_ATTEMPTS,
            )
            return

        delay = CONF_UPDATE_RETRY_BASE_SECONDS * 2**self._retry_count
        self._retry_count += 1

        @callback
        def _retry(_now: dt) -> None:
            self._retry_unsub = None
            self.hass.async_create_task(self.async_request_refresh())

        self._retry_unsub = async_call_later(self.hass, delay, _retry)

    def _record_gear_last_used(self, activities: Any) -> None:
        """Remember when each gear item was last used, across all sports.

        Built from the activities already fetched, so it costs no extra API
        calls. Used to order gear when the gear sort option is "recent".
        Merges into the existing map (keeping the newer date) so a smaller or
        empty response never discards what is already known.
        """
        if not isinstance(activities, list):
            return
        for activity in activities:
            if not isinstance(activity, dict):
                continue
            gear_id = activity.get("gear_id")
            start = activity.get("start_date") or ""
            if gear_id and start > self._gear_last_used.get(str(gear_id), ""):
                self._gear_last_used[str(gear_id)] = start

    async def _fetch_activities(self) -> Tuple[str, list[dict]]:
        _LOGGER.debug("Fetching activities")
        try:
            response = await self.oauth_session.async_request(
                method="GET",
                url="https://www.strava.com/api/v3/athlete/activities?per_page=200",
            )
            response.raise_for_status()
            activities_json = await response.json()
            self._record_gear_last_used(activities_json)
        except aiohttp.ClientError as err:
            _LOGGER.error(f"Error fetching activities: {err}")
            raise UpdateFailed(f"Error fetching activities: {err}") from err
        except json.JSONDecodeError as json_err:
            _LOGGER.error(f"Invalid JSON response: {json_err}")
            raise UpdateFailed(f"Invalid JSON response: {json_err}") from json_err

        # Get selected activity types from config, default to empty list
        # Check both options (for updated configs) and data (for initial configs)
        selected_activity_types = (
            self.entry.options.get(CONF_ACTIVITY_TYPES_TO_TRACK)
            if CONF_ACTIVITY_TYPES_TO_TRACK in self.entry.options
            else (
                self.entry.data.get(CONF_ACTIVITY_TYPES_TO_TRACK)
                if CONF_ACTIVITY_TYPES_TO_TRACK in self.entry.data
                else []
            )
        )

        # Get number of recent activities from config
        num_recent_activities = self.entry.options.get(
            CONF_NUM_RECENT_ACTIVITIES, CONF_NUM_RECENT_ACTIVITIES_DEFAULT
        )

        # First pass: Identify activities needing detailed data
        activities_needing_details = set()
        activities_by_type = {}
        athlete_id = None
        filtered_activity_count = 0

        # Get athlete_id from first activity (needed for summary stats even if no activities match)
        if activities_json:
            athlete_id = int(activities_json[0]["athlete"]["id"])

        for activity in activities_json:
            effective_type = activity.get("sport_type") or activity.get("type")

            # Filter activities based on selected activity types
            # If no activity types selected, skip all activities
            if not selected_activity_types:
                continue
            if effective_type not in SUPPORTED_ACTIVITY_TYPES:
                # Unknown type: bucket as Other if user selected it, otherwise drop
                if CONF_ACTIVITY_TYPE_OTHER in selected_activity_types:
                    effective_type = CONF_ACTIVITY_TYPE_OTHER
                else:
                    continue
            elif effective_type not in selected_activity_types:
                continue

            activity_id = activity["id"]
            filtered_activity_count += 1

            # Track most recent per type
            if effective_type not in activities_by_type:
                activities_by_type[effective_type] = activity_id
                activities_needing_details.add(activity_id)

            # Track first N recent activities (by filtered count, not set size)
            if filtered_activity_count <= num_recent_activities:
                activities_needing_details.add(activity_id)

        _LOGGER.debug(f"Found most recent activities per type: {activities_by_type}")
        _LOGGER.debug(f"Activities needing detailed data: {activities_needing_details}")

        # Second pass: Fetch detailed info for activities that need it
        activities = []
        for activity in activities_json:
            effective_type = activity.get("sport_type") or activity.get("type")

            # Filter activities based on selected activity types
            # If no activity types selected, skip all activities
            if not selected_activity_types:
                continue
            if effective_type not in SUPPORTED_ACTIVITY_TYPES:
                # Unknown type: bucket as Other if user selected it, otherwise drop
                if CONF_ACTIVITY_TYPE_OTHER in selected_activity_types:
                    effective_type = CONF_ACTIVITY_TYPE_OTHER
                else:
                    continue
            elif effective_type not in selected_activity_types:
                continue

            activity_id = int(activity["id"])
            activity_dto = None

            # Fetch detailed info for activities that need it
            if activity_id in activities_needing_details:
                _LOGGER.debug(
                    f"Fetching detailed info for activity {activity_id} (type: {effective_type})"
                )
                try:
                    activity_response = await self.oauth_session.async_request(
                        method="GET",
                        url=(
                            f"https://www.strava.com/api/v3/activities/{activity_id}"
                            "?include_all_efforts=true"
                        ),
                    )
                    if activity_response.status == 200:
                        response_json = await activity_response.json()
                        _LOGGER.debug(f"Activity {activity_id}: {response_json}")
                        activity_dto = response_json
                    else:
                        _LOGGER.warning(
                            f"Failed to fetch activity {activity_id}: {activity_response.status}"
                        )
                        activity_dto = None
                except (aiohttp.ClientError, ValueError, KeyError) as e:
                    _LOGGER.error(f"Error fetching activity {activity_id}: {e}")
                    activity_dto = None

            activities.append(
                self._sensor_activity(
                    activity,
                    activity_dto,
                    effective_type,
                )
            )

        return athlete_id, sorted(
            activities,
            key=lambda activity: activity[CONF_SENSOR_DATE],
            reverse=True,
        )

    def _weekly_activity_window(self) -> tuple[int, int]:
        """Return the current Monday-to-Monday window as Strava timestamps."""
        now = dt.now(ZoneInfo(self.hass.config.time_zone))
        week_start = (now - timedelta(days=now.weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        week_end = week_start + timedelta(days=7)
        return int(week_start.timestamp()), int(week_end.timestamp())

    @callback
    def _cancel_week_rollover_refresh(self) -> None:
        """Cancel the pending week-rollover refresh, if any."""
        if self._week_rollover_unsub is not None:
            self._week_rollover_unsub()
            self._week_rollover_unsub = None

    @callback
    def _schedule_week_rollover_refresh(self, week_end: int) -> None:
        """Refresh once when the weekly window ends so the weekly totals reset.

        Webhooks only fire for new activities, so without this the weekly totals
        would keep last week's values until the next upload. A fixed point in time
        is used (not update_interval) because the coordinator re-arms interval
        timers relative to "now" whenever data is set manually.
        """
        self._cancel_week_rollover_refresh()
        if self._shutdown_requested:
            # The entry was unloaded while an update was still running
            return

        @callback
        def _refresh_on_week_end(_now: dt) -> None:
            self._week_rollover_unsub = None
            self.hass.async_create_task(self.async_request_refresh())

        self._week_rollover_unsub = async_track_point_in_time(
            self.hass,
            _refresh_on_week_end,
            dt.fromtimestamp(week_end, tz=timezone.utc),
        )

    async def _fetch_weekly_totals(self) -> dict:
        """Fetch and aggregate activities in the current Monday-to-Sunday week."""
        after, before = self._weekly_activity_window()
        self._schedule_week_rollover_refresh(before)

        # Only aggregate types the user has selected to track, matching
        # _fetch_activities' filtering behavior.
        selected_activity_types = (
            self.entry.options.get(CONF_ACTIVITY_TYPES_TO_TRACK)
            if CONF_ACTIVITY_TYPES_TO_TRACK in self.entry.options
            else (
                self.entry.data.get(CONF_ACTIVITY_TYPES_TO_TRACK)
                if CONF_ACTIVITY_TYPES_TO_TRACK in self.entry.data
                else []
            )
        )
        summary_activity_types = tuple(
            activity_type
            for activity_type in WEEKLY_SUMMARY_ACTIVITY_TYPES
            if activity_type in selected_activity_types
        )
        weekly_totals = {
            f"weekly_{normalize_activity_type(activity_type)}_totals": {
                "count": 0,
                "distance": 0.0,
                "moving_time": 0,
                "elevation_gain": 0.0,
            }
            for activity_type in summary_activity_types
        }
        if not summary_activity_types:
            return weekly_totals

        page = 1
        while True:
            url = (
                "https://www.strava.com/api/v3/athlete/activities?"
                f"after={after}&before={before}"
                f"&page={page}&per_page={WEEKLY_ACTIVITIES_PER_PAGE}"
            )
            _LOGGER.debug("Fetching weekly activities page %s", page)
            try:
                response = await self.oauth_session.async_request(method="GET", url=url)
                response.raise_for_status()
                activities_json = await response.json()
            except aiohttp.ClientError as err:
                _LOGGER.error(f"Error fetching weekly activities: {err}")
                raise UpdateFailed(f"Error fetching weekly activities: {err}") from err
            except json.JSONDecodeError as json_err:
                _LOGGER.error(f"Invalid weekly activities response: {json_err}")
                raise UpdateFailed(
                    f"Invalid weekly activities response: {json_err}"
                ) from json_err

            if not isinstance(activities_json, list):
                raise UpdateFailed(
                    "Invalid weekly activities response: expected a list"
                )

            for activity in activities_json:
                raw_activity_type = activity.get("sport_type") or activity.get("type")
                activity_category = WEEKLY_SPORT_TYPE_TO_CATEGORY.get(raw_activity_type)
                if activity_category not in summary_activity_types:
                    continue

                totals = weekly_totals[
                    f"weekly_{normalize_activity_type(activity_category)}_totals"
                ]
                totals["count"] += 1
                totals["distance"] += activity.get("distance") or 0
                totals["moving_time"] += activity.get("moving_time") or 0
                totals["elevation_gain"] += activity.get("total_elevation_gain") or 0

            if len(activities_json) < WEEKLY_ACTIVITIES_PER_PAGE:
                break
            page += 1
            if page > WEEKLY_ACTIVITIES_MAX_PAGES:
                _LOGGER.warning(
                    "Reached max page limit (%s) fetching weekly activities; "
                    "totals may be incomplete",
                    WEEKLY_ACTIVITIES_MAX_PAGES,
                )
                break

        return weekly_totals

    async def _fetch_summary_stats(self, athlete_id: str) -> dict:
        _LOGGER.debug("Fetching summary stats")
        response = await self.oauth_session.async_request(
            method="GET", url=_STATS_URL_TEMPLATE % (athlete_id,)
        )
        response.raise_for_status()
        # Return raw API response instead of processed data
        raw_data = await response.json()
        raw_data[CONF_SENSOR_ID] = athlete_id
        return raw_data

    async def _fetch_images(self, activities: list[dict]):
        if not self.entry.options.get(CONF_PHOTOS, False):
            _LOGGER.debug("Fetch photos DISABLED")
            return

        _LOGGER.debug("Fetching images")
        img_urls = []

        cache_threshold = dt.now() - timedelta(hours=CONF_PHOTO_CACHE_HOURS)
        activities_to_fetch = []

        for activity in activities[:CONF_PHOTO_FETCH_INITIAL_LIMIT]:
            activity_id = activity.get(CONF_SENSOR_ID)
            last_update = self.image_updates.get(activity_id, dt(1990, 1, 1))

            if last_update > cache_threshold:
                _LOGGER.debug(
                    f"Skipping photo fetch for activity {activity_id} "
                    f"(cached within last {CONF_PHOTO_CACHE_HOURS} hours)"
                )
                continue

            activities_to_fetch.append(activity_id)

        _LOGGER.debug(f"Fetching photos for {len(activities_to_fetch)} activities")

        for activity_id in activities_to_fetch:
            try:
                response = await self._fetch_photo_with_retry(activity_id)
                if response.status != 200:
                    _LOGGER.warning(
                        f"Failed to fetch photos for activity {activity_id}: "
                        f"status {response.status}"
                    )
                    continue

                self.image_updates[activity_id] = dt.now()
                images_data = await response.json()
                for image in images_data:
                    img_date = dt.strptime(
                        image.get("created_at_local", "2000-01-01T00:00:00Z"),
                        "%Y-%m-%dT%H:%M:%SZ",
                    )
                    img_url = list(image.get("urls").values())[0]
                    img_urls.append(
                        {
                            "date": img_date,
                            "url": img_url,
                            "activity_id": activity_id,
                        }
                    )

                await asyncio.sleep(CONF_PHOTO_FETCH_DELAY_SECONDS)
            except Exception as err:
                _LOGGER.error(
                    f"Error fetching photos for activity {activity_id}: {err}"
                )
                continue

        return img_urls

    async def _fetch_photo_with_retry(self, activity_id: int):
        """Fetch photo with exponential backoff retry logic."""
        url = _PHOTOS_URL_TEMPLATE % (activity_id,)
        last_exception = None

        for attempt in range(CONF_API_RETRY_MAX_ATTEMPTS):
            try:
                response = await self.oauth_session.async_request(method="GET", url=url)

                if response.status == 429:
                    retry_after = int(
                        response.headers.get(
                            "Retry-After",
                            CONF_API_RETRY_BASE_DELAY_SECONDS * (2**attempt),
                        )
                    )
                    if attempt < CONF_API_RETRY_MAX_ATTEMPTS - 1:
                        _LOGGER.warning(
                            f"Rate limit hit for activity {activity_id}, "
                            f"retrying after {retry_after} seconds "
                            f"(attempt {attempt + 1}/{CONF_API_RETRY_MAX_ATTEMPTS})"
                        )
                        await asyncio.sleep(retry_after)
                        continue
                    else:
                        _LOGGER.error(
                            f"Rate limit exceeded for activity {activity_id} "
                            f"after {CONF_API_RETRY_MAX_ATTEMPTS} attempts"
                        )
                        return response

                response.raise_for_status()
                return response

            except aiohttp.ClientResponseError as err:
                if err.status == 429 and attempt < CONF_API_RETRY_MAX_ATTEMPTS - 1:
                    retry_after = int(
                        err.headers.get(
                            "Retry-After",
                            CONF_API_RETRY_BASE_DELAY_SECONDS * (2**attempt),
                        )
                    )
                    _LOGGER.warning(
                        f"Rate limit hit for activity {activity_id}, "
                        f"retrying after {retry_after} seconds "
                        f"(attempt {attempt + 1}/{CONF_API_RETRY_MAX_ATTEMPTS})"
                    )
                    await asyncio.sleep(retry_after)
                    last_exception = err
                    continue
                else:
                    raise
            except aiohttp.ClientError as err:
                if attempt < CONF_API_RETRY_MAX_ATTEMPTS - 1:
                    delay = CONF_API_RETRY_BASE_DELAY_SECONDS * (2**attempt)
                    _LOGGER.warning(
                        f"Error fetching photos for activity {activity_id}: {err}, "
                        f"retrying after {delay} seconds "
                        f"(attempt {attempt + 1}/{CONF_API_RETRY_MAX_ATTEMPTS})"
                    )
                    await asyncio.sleep(delay)
                    last_exception = err
                    continue
                else:
                    raise

        if last_exception:
            raise last_exception

        raise UpdateFailed(
            f"Failed to fetch photos for activity {activity_id} after {CONF_API_RETRY_MAX_ATTEMPTS} attempts"
        )

    async def _fetch_gear(self, athlete_id: str) -> list[dict]:
        """Fetch gear list from Strava API.

        Returns a list of gear items (bikes + shoes), limited to the configured
        number of gear sensors. Items are sorted by distance (most used first) by
        default, or by most recent use when the gear sort option is "recent".
        """
        # Check if gear sensors are enabled
        gear_enabled = (
            self.entry.options.get(CONF_GEAR_ENABLED, False)
            if CONF_GEAR_ENABLED in self.entry.options
            else self.entry.data.get(CONF_GEAR_ENABLED, False)
        )

        if not gear_enabled:
            _LOGGER.debug("Gear sensors are disabled, skipping gear fetch")
            return []

        num_gear_sensors = (
            self.entry.options.get(CONF_NUM_GEAR_SENSORS, CONF_NUM_GEAR_SENSORS_DEFAULT)
            if CONF_NUM_GEAR_SENSORS in self.entry.options
            else self.entry.data.get(
                CONF_NUM_GEAR_SENSORS, CONF_NUM_GEAR_SENSORS_DEFAULT
            )
        )

        try:
            _LOGGER.debug("Fetching athlete data to get gear list")
            response = await self.oauth_session.async_request(
                method="GET",
                url="https://www.strava.com/api/v3/athlete",
            )
            if response.status != 200:
                _LOGGER.warning(f"Failed to fetch athlete data: {response.status}")
                return []

            athlete_data = await response.json()

            # Check for insufficient permissions (missing bikes/shoes in SummaryAthlete)
            if "bikes" not in athlete_data or "shoes" not in athlete_data:
                _LOGGER.warning(
                    "Insufficient permissions to fetch gear data. Please re-authenticate."
                )
                raise ConfigEntryAuthFailed(
                    "Insufficient permissions to fetch gear data. Please re-authenticate."
                )

            bikes = athlete_data.get("bikes", [])
            shoes = athlete_data.get("shoes", [])

            # Combine bikes and shoes
            all_gear = bikes + shoes

            # Sort by distance (descending) - most used gear first
            # Gear without distance will be sorted to the end
            all_gear.sort(key=lambda g: g.get("distance", 0), reverse=True)

            # Optionally order by most recent use instead. The sort is stable, so
            # gear with no activity in the fetched window keeps its distance order
            # and sorts to the end.
            if (
                self.entry.options.get(CONF_GEAR_SORT, CONF_GEAR_SORT_DEFAULT)
                == GEAR_SORT_RECENT
            ):
                all_gear.sort(
                    key=lambda g: self._gear_last_used.get(str(g.get("id", "")), ""),
                    reverse=True,
                )

            # Limit to configured number
            limited_gear = all_gear[:num_gear_sensors]

            _LOGGER.debug(f"Found {len(limited_gear)} gear items to fetch details for")

            # Fetch detailed info for each gear item
            gear_list = []
            for gear_summary in limited_gear:
                gear_id = gear_summary.get("id")
                if not gear_id:
                    continue

                try:
                    gear_details = await self._fetch_gear_details(str(gear_id))
                    if gear_details:
                        # Merge summary data with detailed data
                        merged_gear = {**gear_summary, **gear_details}
                        gear_list.append(merged_gear)
                    else:
                        # Use summary data if details fetch fails
                        gear_list.append(gear_summary)
                except Exception as e:
                    _LOGGER.warning(f"Error fetching details for gear {gear_id}: {e}")
                    # Use summary data if details fetch fails
                    gear_list.append(gear_summary)

            return gear_list
        except (aiohttp.ClientError, ValueError, KeyError) as e:
            _LOGGER.error(f"Error fetching gear list: {e}")
            return []

    async def _fetch_gear_details(self, gear_id: str) -> dict:
        """Fetch detailed gear information from Strava API."""
        if not gear_id:
            return {}

        try:
            _LOGGER.debug(f"Fetching gear details for gear_id: {gear_id}")
            response = await self.oauth_session.async_request(
                method="GET",
                url=f"https://www.strava.com/api/v3/gear/{gear_id}",
            )
            if response.status == 200:
                response_json = await response.json()
                _LOGGER.debug(f"Gear {gear_id}: {response_json}")
                return response_json
            else:
                _LOGGER.warning(f"Failed to fetch gear {gear_id}: {response.status}")
                return {}
        except (aiohttp.ClientError, ValueError, KeyError) as e:
            _LOGGER.error(f"Error fetching gear {gear_id}: {e}")
            return {}

    async def async_update_activity(
        self, activity_id: int | str, **fields: dict
    ) -> None:
        """Update an activity via the Strava API and refresh local state."""
        try:
            await self.oauth_session.async_ensure_token_valid()
        except aiohttp.ClientError as err:
            _LOGGER.error(f"Error ensuring token is valid: {err}")
            raise UpdateFailed(f"Authentication error: {err}") from err

        url = f"https://www.strava.com/api/v3/activities/{activity_id}"
        payload = {k: v for k, v in fields.items() if v is not None}
        updated_activity = None
        last_exception = None

        for attempt in range(CONF_API_RETRY_MAX_ATTEMPTS):
            try:
                response = await self.oauth_session.async_request(
                    method="PUT",
                    url=url,
                    json=payload,
                )

                if response.status == 429:
                    retry_after = int(
                        response.headers.get(
                            "Retry-After",
                            CONF_API_RETRY_BASE_DELAY_SECONDS * (2**attempt),
                        )
                    )
                    if attempt < CONF_API_RETRY_MAX_ATTEMPTS - 1:
                        _LOGGER.warning(
                            f"Rate limit hit updating activity {activity_id}, "
                            f"retrying after {retry_after} seconds "
                            f"(attempt {attempt + 1}/{CONF_API_RETRY_MAX_ATTEMPTS})"
                        )
                        await asyncio.sleep(retry_after)
                        continue
                    raise UpdateFailed(
                        f"Rate limit exceeded updating activity {activity_id} "
                        f"after {CONF_API_RETRY_MAX_ATTEMPTS} attempts"
                    )

                response.raise_for_status()
                updated_activity = await response.json()
                break

            except aiohttp.ClientResponseError as err:
                if err.status in (401, 403):
                    raise ConfigEntryAuthFailed(
                        f"Insufficient permissions to update activity {activity_id}. "
                        "Please re-authenticate the integration."
                    ) from err
                if err.status == 429 and attempt < CONF_API_RETRY_MAX_ATTEMPTS - 1:
                    retry_after = int(
                        err.headers.get(
                            "Retry-After",
                            CONF_API_RETRY_BASE_DELAY_SECONDS * (2**attempt),
                        )
                    )
                    _LOGGER.warning(
                        f"Rate limit hit updating activity {activity_id}, "
                        f"retrying after {retry_after} seconds "
                        f"(attempt {attempt + 1}/{CONF_API_RETRY_MAX_ATTEMPTS})"
                    )
                    await asyncio.sleep(retry_after)
                    last_exception = err
                    continue
                raise UpdateFailed(
                    f"Error updating activity {activity_id}: {err}"
                ) from err
            except aiohttp.ClientError as err:
                last_exception = err
                if attempt < CONF_API_RETRY_MAX_ATTEMPTS - 1:
                    await asyncio.sleep(
                        CONF_API_RETRY_BASE_DELAY_SECONDS * (2**attempt)
                    )
                    continue
                raise UpdateFailed(
                    f"Network error updating activity {activity_id}: {err}"
                ) from err

        if updated_activity is None:
            if last_exception:
                raise last_exception
            raise UpdateFailed(
                f"Failed to update activity {activity_id} "
                f"after {CONF_API_RETRY_MAX_ATTEMPTS} attempts"
            )

        _LOGGER.info(f"Successfully updated activity {activity_id}: {payload}")

        processed = self._sensor_activity(
            updated_activity,
            updated_activity,
            sport_type=updated_activity.get("sport_type"),
        )
        current_data = self.data or {}
        current_activities = current_data.get("activities") or []
        new_activities = []
        updated = False

        for existing in current_activities:
            if existing.get(CONF_SENSOR_ID) == processed.get(CONF_SENSOR_ID):
                new_activities.append(processed)
                updated = True
            else:
                new_activities.append(existing)

        if not updated:
            new_activities.append(processed)

        num_recent_activities = self.entry.options.get(
            CONF_NUM_RECENT_ACTIVITIES, CONF_NUM_RECENT_ACTIVITIES_DEFAULT
        )
        sorted_activities = sorted(
            new_activities,
            key=lambda a: a[CONF_SENSOR_DATE],
            reverse=True,
        )
        limited_activities = sorted_activities[:num_recent_activities]

        self.async_set_updated_data({**current_data, "activities": limited_activities})

    async def async_refresh_activity(self, activity_id: int) -> None:
        if not activity_id:
            return

        try:
            await self.oauth_session.async_ensure_token_valid()
        except aiohttp.ClientError as err:
            _LOGGER.error(
                f"Error ensuring token is valid for activity {activity_id}: {err}"
            )
            return

        try:
            response = await self.oauth_session.async_request(
                method="GET",
                url=(
                    f"https://www.strava.com/api/v3/activities/{activity_id}"
                    "?include_all_efforts=true"
                ),
            )
            response.raise_for_status()
            activity_detail = await response.json()
        except aiohttp.ClientError as err:
            _LOGGER.error(f"Error fetching activity {activity_id}: {err}")
            return
        except json.JSONDecodeError as json_err:
            _LOGGER.error(
                f"Invalid JSON response for activity {activity_id}: {json_err}"
            )
            return

        processed_activity = self._sensor_activity(activity_detail, activity_detail)

        current_data = self.data or {}
        current_activities = current_data.get("activities") or []
        updated = False
        new_activities = []

        for existing in current_activities:
            if existing.get(CONF_SENSOR_ID) == processed_activity.get(CONF_SENSOR_ID):
                new_activities.append(processed_activity)
                updated = True
            else:
                new_activities.append(existing)

        if not updated:
            new_activities.append(processed_activity)

        # Get number of recent activities from config
        num_recent_activities = self.entry.options.get(
            CONF_NUM_RECENT_ACTIVITIES, CONF_NUM_RECENT_ACTIVITIES_DEFAULT
        )

        # Sort activities by date and limit to configured number
        sorted_activities = sorted(
            new_activities,
            key=lambda activity: activity[CONF_SENSOR_DATE],
            reverse=True,
        )

        # Limit to configured number of recent activities
        limited_activities = sorted_activities[:num_recent_activities]

        new_data = {
            **current_data,
            "activities": limited_activities,
        }

        self.async_set_updated_data(new_data)

    def _sensor_activity(
        self, activity: dict, activity_dto: dict, sport_type: str = None
    ) -> dict:
        # Extract device information
        device_name = "Unknown"
        device_type = "Unknown"
        device_manufacturer = "Unknown"

        # Initialize gear information
        gear_id = None
        gear_name = None
        gear_brand = None
        gear_model = None
        gear_distance = None
        gear_description = None
        gear_primary = None
        gear_frame_type = None

        calories_kcal = None

        if activity_dto:
            # Extract gear information if present
            if gear := activity_dto.get("gear"):
                gear_id = gear.get("id")
                gear_name = gear.get("name")
                gear_brand = gear.get("brand_name")
                gear_model = gear.get("model_name")
                gear_distance = gear.get("distance")
                gear_description = gear.get("description")
                gear_primary = gear.get("primary")
                gear_frame_type = gear.get("frame_type")

            # Try to get device info from activity details
            if device_name := activity_dto.get("device_name"):
                device_type = "Device"
            elif activity_dto.get("manual"):
                device_name = "Manual Entry"
                device_type = "Manual"
            elif activity_dto.get("trainer"):
                device_name = "Trainer"
                device_type = "Trainer"

            calories_kcal = activity_dto.get("calories")

        pr_segments: list[str] = []
        kom_segments: list[str] = []
        if activity_dto:
            for effort in activity_dto.get("segment_efforts") or []:
                segment_name = effort.get("name")
                if not segment_name:
                    continue
                if effort.get("pr_rank") == 1:
                    pr_segments.append(segment_name)
                if effort.get("is_kom"):
                    kom_segments.append(segment_name)

        # Fallback to basic location info
        location = (
            activity.get("location_city")
            or activity.get("location_state")
            or "Unknown Location"
        )

        source = activity_dto if activity_dto else activity
        effective_sport_type = sport_type or (
            source.get("sport_type") or source.get("type")
        )

        return {
            CONF_SENSOR_ID: activity.get("id"),
            CONF_SENSOR_TITLE: activity.get("name", "Strava Activity"),
            CONF_SENSOR_CITY: location,
            CONF_SENSOR_ACTIVITY_TYPE: effective_sport_type,
            CONF_SENSOR_DISTANCE: activity.get("distance"),
            CONF_SENSOR_DATE: dt.strptime(
                activity.get("start_date_local", "2000-01-01T00:00:00Z"),
                "%Y-%m-%dT%H:%M:%SZ",
            ),
            CONF_SENSOR_ELAPSED_TIME: activity.get("elapsed_time"),
            CONF_SENSOR_MOVING_TIME: activity.get("moving_time"),
            CONF_SENSOR_KUDOS: activity.get("kudos_count"),
            CONF_SENSOR_ELEVATION: activity.get("total_elevation_gain"),
            CONF_SENSOR_POWER: activity.get("average_watts"),
            CONF_SENSOR_TROPHIES: source.get("achievement_count"),
            CONF_SENSOR_PR_COUNT: source.get("pr_count"),
            CONF_SENSOR_HEART_RATE_AVG: activity.get("average_heartrate"),
            CONF_SENSOR_HEART_RATE_MAX: activity.get("max_heartrate"),
            CONF_SENSOR_CADENCE_AVG: activity.get("average_cadence"),
            CONF_ATTR_START_LATLONG: activity.get("start_latlng"),
            CONF_ATTR_END_LATLONG: activity.get("end_latlng"),
            CONF_ATTR_SPORT_TYPE: effective_sport_type,
            CONF_ATTR_COMMUTE: activity.get("commute", False),
            CONF_ATTR_PRIVATE: activity.get("private", False),
            CONF_ATTR_POLYLINE: activity.get("map", {}).get("summary_polyline", ""),
            CONF_ATTR_PR_SEGMENTS: pr_segments,
            CONF_ATTR_KOM_SEGMENTS: kom_segments,
            # Activity Details
            CONF_SENSOR_CALORIES: calories_kcal,
            # Device source tracking
            CONF_SENSOR_DEVICE_NAME: device_name,
            CONF_SENSOR_DEVICE_TYPE: device_type,
            CONF_SENSOR_DEVICE_MANUFACTURER: device_manufacturer,
            # Gear information
            CONF_SENSOR_GEAR_ID: gear_id,
            CONF_SENSOR_GEAR_NAME: gear_name,
            CONF_SENSOR_GEAR_BRAND: gear_brand,
            CONF_SENSOR_GEAR_MODEL: gear_model,
            CONF_SENSOR_GEAR_DISTANCE: gear_distance,
            CONF_SENSOR_GEAR_DESCRIPTION: gear_description,
            CONF_SENSOR_GEAR_PRIMARY: gear_primary,
            CONF_SENSOR_GEAR_FRAME_TYPE: gear_frame_type,
        }

    def _sensor_summary_stats(self, summary_stats: dict) -> dict:
        """Return raw summary statistics from Strava API."""
        # Return the raw API response directly
        # The sensor will handle extracting the specific values
        return summary_stats
