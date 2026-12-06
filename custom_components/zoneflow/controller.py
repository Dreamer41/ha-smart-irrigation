"""Core scheduler + safety state machine.

This is a line-by-line behavioral port of the confirmed-final
automations.yaml (avocado_deep_soak, avocado_routine_irrigation, and all
five watchdogs). Manual buttons/services call the exact same
`run_deep_soak` / `run_routine_irrigation` coroutines as the daily time
triggers, so there is no separate "manual" code path to drift out of sync
— that drift (manual vs. scheduled diverging) was part of what went wrong
with the earlier ChatGPT-drafted branch.

One deliberate, disclosed simplification vs. the YAML: the original had
two near-duplicate "clear a stuck lock on HA restart" automations
(`avocado_stale_lock_on_startup`, which also force-offs the valve, and
`avocado_startup_lock_reset`, a strict subset of the same behavior). This
port merges them into one `_on_startup` handler that does everything the
richer of the two did. Flagging this explicitly per your rule about never
silently merging/changing behavior beyond what was asked.
"""
from __future__ import annotations

import asyncio
import contextlib
import csv
import functools
import logging
import math
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time, timedelta
from typing import Any

from homeassistant.core import Event, HassJob, HomeAssistant, State, callback
from homeassistant.components import persistent_notification
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import (
    async_call_later,
    async_track_point_in_time,
    async_track_time_interval,
    async_track_state_change_event,
    async_track_sunrise,
    async_track_sunset,
    async_track_time_change,
)
from homeassistant.helpers.sun import get_astral_event_next
import homeassistant.util.dt as dt_util
from homeassistant.const import UnitOfTemperature, UnitOfVolume
from homeassistant import const as ha_const
from homeassistant.util.unit_conversion import SpeedConverter, TemperatureConverter, VolumeConverter

from . import calculations as calc, fao56, flow_meter, issues, master_valve, messages, notification_actions, units, visibility, wu_logic, zone_valve
from .crop_season import CropSeason, async_crop_seasons
from .day_aggregate import DayAggregate
from .area import AREA_SHARED_KEYS, get_area
from .greenhouse import GreenhouseManager
from .const import (
    CONF_CLIMATE,
    DEFAULT_CLIMATE,
    DEFAULT_SUN_EXPOSURE,
    KC_CLIMATE_DAYS,
    KC_GREEN_UP_DOY,
    SOUTHERN_HEMISPHERE_SHIFT_DAYS,
    SUN_EXPOSURE_FACTORS,
    GREENHOUSE_NUMBERS,
    RAIN_HISTORY_DEPTH_DAYS,
    CONF_HUMIDITY_ENTITY,
    CONF_RAIN_SENSOR_ENTITY,
    CONF_RAIN_SENSOR_INVERTED,
    CONF_SOLAR_ENTITY,
    CONF_WIND_ENTITY,
    RAIN_SENSOR_ESTIMATE_MAX_MM_DAY,
    RAIN_SENSOR_STUCK_SECONDS,
    WIND_HOLD_SEED_KMH,
    WIND_MAX_AGE_SECONDS,
    ET0_HISTORY_DAYS,
    FAO56_OFFER_DAYS,
    CONF_CLIMATE_DRYNESS,
    CONF_COASTAL,
    CONF_WIND_EXPOSURE,
    CONF_WIND_SENSOR_HEIGHT_M,
    DEFAULT_WIND_EXPOSURE,
    DEFAULT_WIND_SENSOR_HEIGHT_M,
    WIND_EXPOSURE_M_S,
    DEEP_SOAK_INTERVAL_BUFFER_SECONDS,
    ROUTINE_INTERVAL_BUFFER_SECONDS,
    FLOW_MEASURE_MIN_MINUTES,
    FLOW_METER_SETTLE_SECONDS,
    FLOW_MEASURE_MINUTES,
    DEEP_SOAK_RAIN_72H_EXTRA_MM,
    RAIN_CREDIT_FIRST_CHECK_SECONDS,
    REPAIR_CHECK_INTERVAL_SECONDS,
    REPAIR_FIRST_CHECK_SECONDS,
    FROST_TEMP_MAX_AGE_SECONDS,
    FROST_TEMP_MIN_PLAUSIBLE_C,
    HOLD_RETRY_COUNT,
    HOLD_RETRY_SECONDS,
    WAITING_HOLD_CODES,
    LEVEL_INFO,
    LEVEL_WARNING,
    NOTIFY_NONE,
    NOTIFY_WARNINGS,
    CYCLE_STOP_TIMEOUT_SECONDS,
    SHUTDOWN_CONFIRM_SECONDS,
    SHUTDOWN_STOP_TIMEOUT_SECONDS,
    OPEN_RUN_MARGIN_SECONDS,
    VALVE_CLOSE_CONFIRM_SECONDS,
    CONF_UNIT_SYSTEM,
    CONF_CSV_PATH,
    CONF_DEEP_SOAK_ENABLED,
    CONF_DEEP_SOAK_SUN_MODE,
    CONF_DEEP_SOAK_SUN_OFFSET_MINUTES,
    CONF_DEEP_SOAK_TIME,
    CONF_DRAINAGE,
    CONF_FLOW_METER_ENTITY,
    CONF_MASTER_VALVE_ENTITY,
    CONF_MASTER_VALVE_NORMALLY_OPEN,
    CONF_GROWTH_RAMP_PROFILE,
    CONF_IRRIGATION_METHOD,
    CONF_NOTIFY_ENTITY,
    CONF_OUTDOOR_TEMP_ENTITY,
    CONF_PUMP_ID,
    CONF_PUMP_POWER_ENTITY,
    CONF_AREA_ID,
    CONF_START_STATE,
    CONF_RAIN_COUNTER_ENTITY,
    CONF_RAIN_SOURCE,
    CONF_ROUTINE_SUN_MODE,
    CONF_ROUTINE_SUN_OFFSET_MINUTES,
    CONF_ROUTINE_TIME,
    CONF_SUMMARY_TIME,
    CONF_FERTILIZE_TIME,
    DEFAULT_DEEP_SOAK_TIME,
    DEFAULT_ROUTINE_TIME,
    DEFAULT_SUMMARY_TIME,
    DEFAULT_FERTILIZE_TIME,
    CONF_SLOPE,
    CONF_SOIL_MOISTURE_ENTITY,
    CONF_SOIL_TYPE,
    CONF_FAN_ENTITIES,
    CONF_HEATER_ENTITIES,
    CONF_INSIDE_HUMIDITY_ENTITY,
    CONF_BACKUP_TEMP_ENTITIES,
    CONF_INSIDE_TEMP_ENTITY,
    CONF_LIGHT_ENTITY,
    CONF_MISTER_ENTITIES,
    CONF_VALVE_ENTITY,
    CONF_VENT_ENTITIES,
    CONF_WEATHER_ENTITY,
    CONF_ZONE_TYPE,
    DEFAULT_ZONE_TYPE,
    ZONE_TYPE_OUTDOOR,
    DAILY_SHIFT_TIME,
    DEFAULT_DEEP_SOAK_ENABLED,
    DEFAULT_DRAINAGE,
    DEFAULT_GROWTH_RAMP_PROFILE,
    DEFAULT_IRRIGATION_METHOD,
    DEFAULT_SLOPE,
    DEFAULT_SOIL_TYPE,
    SOIL_HOLDING_MM_PER_M,
    WETTED_SHARE_BY_METHOD,
    DEMAND_MODEL_ET,
    DEMAND_MODEL_FAO56,
    MULCH_STATUS_NOT_MULCHED,
    CONF_USE_WU,
    CONF_PARENT_ZONE,
    CROP_INHERITED_KEYS,
    DELIVERY_FLOW,
    DOMAIN,
    FLOW_HIGH_FACTOR,
    FLOW_HIGH_SECONDS,
    FLOW_LEARN_MIN_MINUTES,
    FLOW_LEARN_WEIGHT,
    FLOW_LOW_SHARE,
    FLOW_POLL_SECONDS,
    FLOW_START_GRACE_SECONDS,
    WU_CLIMATE_AGGREGATES,
    WU_DATA_KEY,
    EVENT_LOG,
    GROWTH_RAMP_CURVES,
    GROWTH_RAMP_CUSTOM,
    GROWTH_RAMP_OFF,
    GROWTH_STAGE_MODE_AUTO,
    NUMBER_DEFAULTS,
    NUMBER_DEFS,
    SOIL_MOISTURE_STALE_SECONDS,
    SOIL_WET_HOLD_ALERT_INTERVALS,
    POWER_LOSS_GRACE_MINUTES,
    PUMP_POWER_WAIT_TIMEOUT_SECONDS,
    STALE_LOCK_MINUTES,
    STARTUP_GRACE_SECONDS,
    SUN_MODE_AFTER_SUNRISE,
    SUN_MODE_AFTER_SUNSET,
    SUN_MODE_BEFORE_SUNRISE,
    SUN_MODE_BEFORE_SUNSET,
    SUN_MODE_FIXED,
    DEFAULT_SUN_MODE,
    DEFAULT_SUN_OFFSET_MINUTES,
    SERVICE_RUN_BUTTON_MINUTES,
    SOIL_WET_STOP,
    VALVE_STUCK_MARGIN_MINUTES,
    VALVE_STUCK_MAX_RETRIES,
    VALVE_STUCK_RETRY_MINUTES,
    VALVE_STUCK_ON_MINUTES,
    RAIN_MAX_PLAUSIBLE_JUMP_MM,
    RAIN_RATE_MAX_GAP_SECONDS,
    RAIN_SOURCE_AMOUNT,
    RAIN_SOURCE_OPTIONS,
    RAIN_SOURCE_RATE,
    RAIN_SOURCE_TIPS,
    RAIN_SOURCE_TOTAL,
    RAIN_UNIT_TO_MM,
)
from .rain_tracker import MANUAL_RAIN_MAX_AGE_MINUTES, RAIN_WINDOWS_MINUTES, SHORT_RAIN_WINDOWS
from .state_store import IrrigationStateStore

SIGNIFICANT_RAIN_ALERT_QUIET_SECONDS = 24 * 3600

# Weather forecasts report precipitation in the weather entity's own unit.
PRECIP_UNIT_TO_MM = {"mm": 1.0, "cm": 10.0, "in": 25.4}


def _state_temp_c(state: State | None) -> float | None:
    """A temperature entity's current reading in degC, or None if it isn't
    a number. Everything inside ZoneFlow (thresholds, the peak/min
    registers, ET0) is in degC, but Home Assistant reports a temperature
    sensor in the instance's own unit system -- so an HA set to Fahrenheit
    hands over 89.6 for a 32C afternoon. The sensor's unit_of_measurement
    decides the conversion; no unit at all is treated as degC, which is
    what ZoneFlow always assumed before this existed."""
    if state is None:
        return None
    try:
        value = float(state.state)
    except (TypeError, ValueError):
        return None
    unit = state.attributes.get("unit_of_measurement")
    if unit in (UnitOfTemperature.FAHRENHEIT, UnitOfTemperature.KELVIN):
        # Rounded so 78.8F shows as 26.0, not 25.999999999999996.
        return round(TemperatureConverter.convert(value, unit, UnitOfTemperature.CELSIUS), 2)
    return value



def _weather_temp_c(state: State | None) -> float | None:
    """A weather entity's current temperature in degC (its
    temperature_unit decides the conversion), or None."""
    if state is None or state.state in ("unavailable", "unknown"):
        return None
    try:
        value = float(state.attributes.get("temperature"))
    except (TypeError, ValueError):
        return None
    unit = state.attributes.get("temperature_unit")
    if unit in (UnitOfTemperature.FAHRENHEIT, UnitOfTemperature.KELVIN):
        return round(TemperatureConverter.convert(value, unit, UnitOfTemperature.CELSIUS), 2)
    return value


_LOGGER = logging.getLogger(__name__)

# Longest a phone notification may hold up the watering logic that logs it.
NOTIFY_TIMEOUT_SECONDS = 20
# How long a valve entity that reports "closing" is given to finish before it counts as unconfirmed.
VALVE_CLOSING_CONFIRM_SECONDS = 60


# hass.data key: pump lock key -> {"zones": entry ids that were waiting, "until": time the
# handing-over zone closes} while it keeps its own valve open for the next one (valve overlap).
PUMP_HANDOVER_KEY = f"{DOMAIN}_pump_handover"


def _parse_hms(value: str) -> dt_time:
    h, m, s = (int(p) for p in value.split(":"))
    return dt_time(hour=h, minute=m, second=s)


# How a pulse loop ended (see _execute_pulses).
_DONE = "done"
_ABORTED = "aborted"
_RAIN = "rain"
_SOIL = "soil"  # stopped between pulses: the soil probe reads wet
_STOPPED = "stopped"
# A service run ended by the person (Service Mode switched off).
_USER_STOPPED = "user_stopped"
# A watering cycle stopped because the zone was paused.
_PAUSED = "paused"
# Stopped because far more water ran than the zone takes (a burst or loose pipe, 1.8).
_HIGH_FLOW = "high_flow"

# Service / check runs: never counted as watering (see start_service_run).
SERVICE_RUN_KIND = "Service Run"
# The settings the Longest Valve Open Time is worked out from (valve_open_times).
VALVE_OPEN_KEYS = frozenset({
    "flow_rate_mm_per_min", "target_weekly_mm", "target_weekly_hot_mm", "target_weekly_cool_mm",
    "routine_interval_days", "routine_interval_hot_days", "routine_pulse_count", "deep_soak_pulse_count",
    "deep_soak_target_mm", "max_runtime_minutes", "deep_soak_max_runtime_minutes",
    "service_mode_auto_off_minutes", "mulch_et_adjustment_pct",
    "routine_min_pulse_minutes", "deep_soak_min_pulse_minutes", "valve_timer_minutes",
    "flow_time_allowance_pct",
})
# 1.8: the root-zone settings (the interval and the dose follow them).
ROOT_ZONE_KEYS = frozenset({"root_depth_mm", "soil_holding_mm_per_m", "allowed_depletion_pct", "wetted_area_pct"})
# Home Assistant 2024.4+: a sensor that reports the same value again.
EVENT_STATE_REPORTED = getattr(ha_const, "EVENT_STATE_REPORTED", None)
WATER_LEDGER_DAYS = 400

# Cycle kinds (as logged) -> the keys used by the message catalog and the
# Status sensor's decisions.
_CYCLE_KEYS = {
    "Deep Soak": "deep_soak",
    "Routine Irrigation": "routine",
    SERVICE_RUN_KIND: "service_run",
    "Test Pulse": "test_pulse",
}


def _tracked_run(func):
    """Marks a public run (deep soak, routine, test pulse) as in progress,
    so a reload or shutdown can wait for it to wind down; refuses to start
    one once the zone is stopping."""

    @functools.wraps(func)
    async def wrapper(self, *args, **kwargs):
        if self._stopping:
            return None
        task = asyncio.current_task()
        self._runs.add(task)
        self._idle.clear()
        try:
            return await func(self, *args, **kwargs)
        except asyncio.CancelledError:
            # Cancelled anywhere in the run (queued on the pump, preamble,
            # mid-pulse...): the pulse loop has already closed its valve;
            # free the lock this run took, once the valve is confirmed
            # closed, rather than blocking the zone for 3 hours.
            if (
                self.store.state.lock_on
                and self._lock_owner is task
                and await self._valve_confirmed_closed(self.store.state.lock_valve or self.valve_entity)
            ):
                await self._set_lock(False)
            raise
        finally:
            self._runs.discard(task)
            if not self._runs:
                self._idle.set()

    return wrapper


MAX_PLAUSIBLE_WIND_M_S = 75.0  # above a hurricane: a sentinel such as 6553.5 or "inf", not wind


def _plausible_wind(value: float) -> float | None:
    return value if math.isfinite(value) and 0 <= value <= MAX_PLAUSIBLE_WIND_M_S else None


@dataclass(frozen=True)
class RootZone:
    """The zone's root zone now (1.8): what it holds (TAW), what the plant can use before it feels
    dry (RAW = p x TAW), the plant's daily use and the most days between waterings that allows."""

    taw_mm: float
    raw_mm: float
    p: float
    etc_mm_day: float | None
    max_interval_days: int | None


class ZoneFlowController:
    """Owns all scheduling, safety watchdogs, and irrigation state."""

    def __init__(self, hass: HomeAssistant, entry) -> None:
        self.hass = hass
        self.entry = entry
        self.store = IrrigationStateStore(hass, entry.entry_id)
        self.numbers: dict[str, Any] = {}  # key -> NumberEntity, registered at platform setup
        self._unsubs: list[Any] = []
        self._valve_stuck_cancel = None
        self._crop_seasons: dict[str, CropSeason] = {}  # data/crop_kc.json, loaded in async_setup
        self._valve_stuck_retries = 0
        self._opened_this_run = False  # a pulse of the running cycle really opened the valve
        self._open_refused = False  # the cycle's valve was offline and was never opened (1.8.3)
        self._valve_stuck_fired = False  # the watchdog fired and the valve has not reported closed since
        self._valve_open_since = None  # when the valve first opened (or began to), for the stuck-valve watchdog
        self._power_loss_cancel = None
        self._lock_stale_cancel = None
        self._abort_event = asyncio.Event()
        # Length (minutes) of the pulse ZoneFlow itself is running right now,
        # or None -- lets the stuck-valve watchdog tell a planned long pulse
        # from a valve that failed to close (see VALVE_STUCK_MARGIN_MINUTES).
        self._expected_pulse_minutes: float | None = None
        self._startup_unsub = None
        self._setup_ts = 0.0
        # Runs in progress (run_deep_soak / run_routine_irrigation /
        # test_pulse, tracked by @_tracked_run) -- a reload or shutdown
        # waits for them to wind down before this zone lets go. _stopping
        # is set once, when the zone is unloaded or Home Assistant shuts
        # down; nothing new starts after that.
        self._stopping = False
        self._runs: set[asyncio.Task] = set()
        self._idle = asyncio.Event()
        self._idle.set()
        # The cycle currently running: its kind, the valve it opened (a
        # reload can change the zone's valve setting mid-cycle), the
        # minutes it has given so far, and when the open pulse started.
        self._cycle_kind = ""
        self._cycle_valve: str | None = None
        self._delivered_minutes = 0.0
        self._pulse_started_ts: float | None = None
        self._lock_owner: asyncio.Task | None = None
        self._last_outcome: str | None = None
        # Service / check runs (buttons and the Service Mode switch): whether
        # one is running, the person's "stop" for it, and entities to tell.
        self._service_active = False
        self._service_stop = asyncio.Event()
        self._service_listeners: list[Any] = []
        # The Status sensor: told when something it shows changes (a
        # decision, the lock, a service run) so it doesn't wait for a poll.
        self._status_listeners: list[Any] = []
        # A run queued behind another zone on the shared pump: its kind.
        self._waiting_pump_kind: str | None = None
        # Set while the zone is paused: stops a watering cycle that is
        # already running or queued for the pump (not a service run).
        self._paused_event = asyncio.Event()
        self._resume_cancel: Any = None  # the Paused Until timer
        # A "run now" press is being evaluated (not counted as a held-back
        # day in the weekly summary).
        self._manual_press = False
        # Flow-rate measurement (options -> Flow rate): whether the service
        # run now is one, the litres the last run moved, and how long its
        # valve was really open (seconds).
        self._measuring = False
        self._run_liters: float | None = None
        # 1.8: litres through the flow meter during a run (flow_meter.FlowTracker), and watering to it.
        self._flow: flow_meter.FlowTracker | None = None
        self._flow_tick = asyncio.Event()
        self._flow_target_l: float | None = None  # set by a watering that stops on the meter
        self._flow_used = False  # this run stopped its pulses on the meter (not fallen back to time)
        self._flow_fell_back = False  # the meter stopped counting: the rest of the run is timed
        self._flow_end_reasons: list[str] = []
        self._flow_close_l: float | None = None
        self._flow_last_target_l = 0.0
        self._high_flow_since: float | None = None
        self._high_flow_closed = False
        # The pump lock was handed to the next zone before this valve closed (valve overlap).
        self._pump_handed_over = False
        # Set on the zone that received the pump this way: its pump-power audit waits until then.
        self._audit_not_before: float | None = None
        self._open_seconds = 0.0
        self._pump_check_seconds = 0.0
        # Frost guard: the cycles waiting for it to warm up (deep soak is
        # always re-checked before the routine), the pending hourly
        # re-check, how many re-checks this wait has had, whether one is
        # running now, and which cycles have already sent their message.
        self._hold_held: set[str] = set()
        self._hold_retry_cancel: Any = None
        self._hold_rechecks = 0
        self._hold_rechecking = False
        self._hold_notified: set[tuple[str, str]] = set()  # (cycle, reason) already told by phone
        self._service_counted = False
        # Greenhouse / indoor climate control (1.6). Does nothing for a zone
        # with no climate devices.
        self.greenhouse = GreenhouseManager(self, lambda: STARTUP_GRACE_SECONDS)
        # The plant in this zone (plants.ZonePlants), set once the entities exist.
        self.plants: Any = None

    # ------------------------------------------------------------------
    # Config accessors
    # ------------------------------------------------------------------
    # NOTE on the options-first pattern below: the options flow (§ config
    # flow "Configure") writes into entry.options, not entry.data -- every
    # property here must check entry.options first (falling back to
    # entry.data, which is what the entry has at initial creation) or a
    # change made through Options silently never takes effect. This used to
    # be inconsistent (several of these read entry.data only), which meant
    # reconfiguring e.g. the pump-power entity or soil type via Options
    # looked like it saved (entry.options really did update) but the
    # running controller kept using the original value forever. Fixed here
    # across the board rather than just for the new pump_id field below.
    @property
    def zone_type(self) -> str:
        """outdoor / greenhouse / indoor. A zone made before 1.6 has none
        stored and is an outdoor zone, exactly as it always was. A crop is
        whatever its greenhouse is."""
        parent = self.parent_entry
        source = {**parent.data, **parent.options} if parent is not None else {
            **self.entry.data, **self.entry.options
        }
        return source.get(CONF_ZONE_TYPE, DEFAULT_ZONE_TYPE)

    # ------------------------------------------------------------------
    # Greenhouse crops (1.6.1): a zone that belongs to a greenhouse
    # ------------------------------------------------------------------
    @property
    def parent_entry_id(self) -> str | None:
        return self.entry.options.get(CONF_PARENT_ZONE, self.entry.data.get(CONF_PARENT_ZONE)) or None

    @property
    def parent_entry(self):
        """The greenhouse this zone is a crop of (its config entry), or None."""
        entry_id = self.parent_entry_id
        if not entry_id or entry_id == self.entry.entry_id:  # a zone can't be a crop of itself
            return None
        return self.hass.config_entries.async_get_entry(entry_id)

    @property
    def area_entry_id(self) -> str | None:
        """The area this zone is in (the entry id), or None. A crop is in its
        greenhouse's area."""
        parent = self.parent_entry
        source = parent if parent is not None else self.entry
        return source.options.get(CONF_AREA_ID, source.data.get(CONF_AREA_ID)) or None

    @property
    def area(self):
        """The AreaController of this zone's area, or None."""
        return get_area(self.hass, self.area_entry_id)

    @property
    def garden_area(self) -> str | None:
        """The area's name, as the cards show it."""
        area = self.area
        return area.name if area is not None else None

    def _own_value(self, key: str) -> Any:
        return self.entry.options.get(key, self.entry.data.get(key)) or None

    def _area_value(self, key: str) -> Any:
        """The zone's own sensor for `key`, else its area's."""
        own = self._own_value(key)
        if own:
            return own
        area = self.area
        return (area.option(key) or None) if area is not None else None

    def area_overrides(self) -> list[str]:
        """Which of the area's shared settings this zone does its own way: it
        has one of its own and the area has a different one."""
        area = self.area
        if area is None:
            return []
        out = []
        for key in AREA_SHARED_KEYS:
            own, shared = self._own_value(key), area.option(key) or None
            if own and shared and own != shared:
                out.append(key)
        return out

    def own_controls(self) -> dict[str, str]:
        """This zone's own Pause switch and Snooze button, for the cards."""
        registry = er.async_get(self.hass)
        entry_id = self.entry.entry_id
        found = {
            "pause": registry.async_get_entity_id("switch", DOMAIN, f"{entry_id}_pause"),
            "snooze": registry.async_get_entity_id("button", DOMAIN, f"{entry_id}_snooze_today"),
        }
        return {key: value for key, value in found.items() if value}

    def area_entities(self) -> dict[str, str]:
        """The area's Pause switch and Snooze button, for the cards."""
        area_id = self.area_entry_id
        if not area_id or self.area is None:
            return {}
        registry = er.async_get(self.hass)
        found = {
            "pause": registry.async_get_entity_id("switch", DOMAIN, f"{area_id}_pause"),
            "snooze": registry.async_get_entity_id("button", DOMAIN, f"{area_id}_snooze_today"),
        }
        return {key: value for key, value in found.items() if value}

    def area_note(self) -> str:
        """The overrides in words, in the user's language ("" when none)."""
        area = self.area
        if area is None:
            return ""
        return " ".join(
            self._msg(f"area.override.{key}", area=area.name) for key in self.area_overrides()
        )

    @property
    def rain_from_area(self) -> bool:
        """The zone reads its rain from its area's gauge (it has none of its own)."""
        area = self.area
        return bool(self.is_outdoor and area is not None and area.rain_counter_entity and not self._own_value(CONF_RAIN_COUNTER_ENTITY))

    @property
    def rain_mm_per_tip(self) -> float:
        """Tip size of the gauge in use: the area's, or this zone's own slider."""
        area = self.area
        if self.rain_from_area and area is not None:
            return area.rain_mm_per_tip
        return self.number("rain_mm_per_tip")

    async def on_area_paused(self) -> None:
        """The area was paused: stop what this zone is doing, as its own Pause does."""
        self._paused_event.set()
        self._cancel_hold_wait()

    async def on_area_resumed(self) -> None:
        """An area or greenhouse stopped pausing this zone: free it unless
        something else still does."""
        if not self.paused:
            self._paused_event.clear()

    @property
    def is_crop(self) -> bool:
        return self.parent_entry is not None

    @property
    def crops(self) -> list[Any]:
        """The loaded zones that are crops of this one."""
        return [
            c for c in self.hass.data.get(DOMAIN, {}).values()
            if c is not self and getattr(c, "parent_entry_id", None) == self.entry.entry_id
        ]

    @property
    def is_outdoor(self) -> bool:
        return self.zone_type == ZONE_TYPE_OUTDOOR

    @property
    def valve_entity(self) -> str | None:
        """What this zone waters through. Required for an outdoor zone; a
        greenhouse or indoor zone may have none (climate control only), in
        which case nothing here ever waters."""
        return self.entry.options.get(CONF_VALVE_ENTITY, self.entry.data.get(CONF_VALVE_ENTITY)) or None

    @property
    def has_valve(self) -> bool:
        return bool(self.valve_entity)

    @property
    def run_in_progress(self) -> bool:
        """A watering is running, or about to: saving a setting kept in the config entry would
        reload the zone and stop it."""
        return bool(self.store.state.lock_on or self._runs or self._service_active)

    def _refuse_without_valve(self) -> None:
        if not self.has_valve:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="zone_has_no_valve")

    def _climate_option(self, key: str) -> Any:
        parent = self.parent_entry
        if parent is not None and key in CROP_INHERITED_KEYS:
            return parent.options.get(key, parent.data.get(key))  # a crop uses its greenhouse's
        return self.entry.options.get(key, self.entry.data.get(key))

    @property
    def inside_temp_entity(self) -> str | None:
        return self._climate_option(CONF_INSIDE_TEMP_ENTITY) or None

    @property
    def backup_temp_entities(self) -> list[str]:
        return list(self._climate_option(CONF_BACKUP_TEMP_ENTITIES) or [])

    @property
    def inside_humidity_entity(self) -> str | None:
        return self._climate_option(CONF_INSIDE_HUMIDITY_ENTITY) or None

    @property
    def light_entity(self) -> str | None:
        return self._climate_option(CONF_LIGHT_ENTITY) or None

    @property
    def outside_temp_entity(self) -> str | None:
        """The outside sensor itself. Outdoor zones water by it (that is
        outdoor_temp_entity below); greenhouse and indoor zones keep it for
        the ventilation gate (1.6), and water by the inside sensor."""
        return self._area_value(CONF_OUTDOOR_TEMP_ENTITY)

    @property
    def fan_entities(self) -> list[str]:
        return list(self._climate_option(CONF_FAN_ENTITIES) or [])

    @property
    def vent_entities(self) -> list[str]:
        return list(self._climate_option(CONF_VENT_ENTITIES) or [])

    @property
    def mister_entities(self) -> list[str]:
        return list(self._climate_option(CONF_MISTER_ENTITIES) or [])

    @property
    def heater_entities(self) -> list[str]:
        return list(self._climate_option(CONF_HEATER_ENTITIES) or [])

    @property
    def has_climate_devices(self) -> bool:
        return bool(self.fan_entities or self.vent_entities or self.mister_entities or self.heater_entities)

    @property
    def pump_power_entity(self) -> str | None:
        """Optional. Without it, the pump-audit watchdog is skipped
        entirely (see _execute_pulses) rather than warning on every pulse
        about a "low" reading that was never real to begin with."""
        return self.entry.options.get(CONF_PUMP_POWER_ENTITY, self.entry.data.get(CONF_PUMP_POWER_ENTITY))

    @property
    def pump_id(self) -> str | None:
        """Optional, arbitrary string naming which physical pump this
        zone's valve draws from -- see const.py's CONF_PUMP_ID comment and
        _pump_lock_key below for why this is separate from
        pump_power_entity. Empty string (the config-flow field's default)
        and unset both mean "no explicit id given," normalized to None."""
        return self.entry.options.get(CONF_PUMP_ID, self.entry.data.get(CONF_PUMP_ID)) or None

    @property
    def rain_counter_entity(self) -> str | None:
        """Optional. Without it, every rain-aware gate simply never fires
        -- rain_windows()/today_rain_mm() naturally return 0.0 for an
        empty tracker, which is the correct "assume no rain" fallback."""
        if not self.is_outdoor:
            return None  # a roof: no rain gauge
        return self._area_value(CONF_RAIN_COUNTER_ENTITY)

    @property
    def rain_source_type(self) -> str:
        """What the rain gauge sensor reports: tips (a counter, the default),
        total_mm (a running total in mm) or rate_mm_h."""
        if self.rain_from_area:
            return self.area.rain_source_type  # the gauge is the area's: so is its type
        value = self.entry.options.get(CONF_RAIN_SOURCE, self.entry.data.get(CONF_RAIN_SOURCE))
        return value if value in RAIN_SOURCE_OPTIONS else RAIN_SOURCE_TIPS

    def _rain_unit_factor(self, new_state: State) -> float:
        """A total or rate in inches (or cm) as mm."""
        unit = str(new_state.attributes.get("unit_of_measurement") or "").strip().lower()
        return RAIN_UNIT_TO_MM.get(unit, 1.0)

    def _rain_mm_factor(self) -> float:
        """mm per unit of the stored rain total: the tip size for a tip
        counter, 1 for a total or rate that is already in mm."""
        if self.rain_source_type == RAIN_SOURCE_TIPS:
            return self.rain_mm_per_tip
        return 1.0

    def _reset_rain_if_source_changed(self) -> None:
        """The stored rain history is in the units of one sensor and type;
        when either changes it would read as a jump, so it starts again."""
        state = self.store.state
        signature = f"{self.rain_source_type}|{self.rain_counter_entity or ''}"
        if state.rain_source_signature is not None and state.rain_source_signature != signature:
            state.rain_counter_total_tips = state.rain_counter_last_tips = None
            state.rain_counter_drop_from = state.rain_counter_drop_ts = None
            state.rain_counter_since_drop_tips = 0.0
            state.rain_samples = []
            state.rain_midnight_baseline_mm = 0.0
            state.rain_samples_mm_per_tip = None
            state.rain_rate_last_mm_h = state.rain_rate_last_ts = None
        state.rain_source_signature = signature

    @property
    def uses_wu(self) -> bool:
        """Weather Underground rain (1.6.1): only for an outdoor zone without
        a rain gauge that opted in. A gauge always wins."""
        if not self.is_outdoor or self.rain_counter_entity:
            return False
        return bool(self.entry.options.get(CONF_USE_WU, self.entry.data.get(CONF_USE_WU, False)))

    def _wu(self):
        """The shared Weather Underground poller, if this zone uses it and it
        is loaded."""
        return self.hass.data.get(WU_DATA_KEY) if self.uses_wu else None

    @property
    def uses_wu_climate(self) -> bool:
        """Wind, humidity and sunshine borrowed from the Weather Underground stations (1.8): any
        outdoor zone, rain gauge or not, while the poller has Borrow Wind, Humidity and Sunshine on.
        Used only where the zone's own sensor and its weather entity have nothing (_close_et0_day)."""
        source = self.hass.data.get(WU_DATA_KEY)
        return self.is_outdoor and source is not None and source.climate_enabled

    @callback
    def on_wu_climate(self, reading: dict[str, Any], ts: float) -> None:
        """A poll's borrowed wind (m/s), humidity (%) and sunshine (W/m2): into the day aggregates.
        A reading the stations did not have is a gap. Saved by the heartbeat, like the sensors."""
        for key, field in WU_CLIMATE_AGGREGATES.items():
            agg = self._aggregate(key)
            agg.add(ts, reading.get(field))
            self._put_aggregate(key, agg)

    def _end_stale_wu_climate(self, now_ts: float) -> None:
        """A borrowed reading holds CLIMATE_HOLD_SECONDS after its poll; after that (the poller stopped,
        the setting was turned off, the zone moved under a roof) the day has a gap there."""
        for key in WU_CLIMATE_AGGREGATES:
            data = self.store.state.day_aggregates.get(key)
            if not data:
                continue
            agg = self._aggregate(key)
            if agg.last_value is not None and agg.last_ts is not None and now_ts - agg.last_ts > wu_logic.CLIMATE_HOLD_SECONDS:
                agg.add(agg.last_ts + wu_logic.CLIMATE_HOLD_SECONDS, None)
                self._put_aggregate(key, agg)

    def wu_watering_slots(self, now_ts: float) -> list[float]:
        """The next scheduled starts, for the poller's watering mode."""
        if not self.has_valve:
            return []
        slots = [self.next_slot("routine", now_ts)]
        if self.deep_soak_enabled:
            slots.append(self.next_slot("deep_soak", now_ts))
        return slots

    @callback
    def on_wu_rain(self) -> None:
        """New Weather Underground rain: heavy-rain dry-down and status."""
        self._check_significant_rain()
        self._notify_status()

    async def _refresh_wu_rain(self) -> None:
        """Before a watering looks at the rain: fresh WU data if the last
        poll is older than 15 minutes."""
        source = self._wu()
        if source is not None:
            await source.async_refresh_if_stale()

    @property
    def outdoor_temp_entity(self) -> str | None:
        """Optional. Without it, the "Fallback / Manual Temperature" slider
        picks the hot/cool/normal tier -- see watering_temp."""
        if not self.is_outdoor:
            return self.inside_temp_entity  # under a roof, water by the inside temperature
        return self._area_value(CONF_OUTDOOR_TEMP_ENTITY)

    @property
    def master_valve_entity(self) -> str | None:
        """The master (backup) shut-off valve upstream of this zone (1.8, master_valve.py), or None."""
        if not self.valve_entity:
            return None
        entity = self.entry.options.get(CONF_MASTER_VALVE_ENTITY, self.entry.data.get(CONF_MASTER_VALVE_ENTITY)) or None
        if entity and zone_valve.is_opensprinkler_station(self.hass, entity):
            return None  # OpenSprinkler opens its own master with the station (1.8.2)
        return entity

    @property
    def master_valve_normally_open(self) -> bool:
        """The master valve is open without power (a relay switched ON closes it). Default: closed."""
        return bool(self.entry.options.get(CONF_MASTER_VALVE_NORMALLY_OPEN, self.entry.data.get(CONF_MASTER_VALVE_NORMALLY_OPEN, False)))

    def _master(self) -> master_valve.MasterValve | None:
        entity = self.master_valve_entity
        return master_valve.get(self.hass, entity) if entity else None

    async def master_valve_stopped_run(self) -> None:
        """The master valve closed for safety while this zone's run held it: stop the run."""
        await self._set_abort(True)
        await self._set_lock(False)

    async def log_master_valve_closed(self, reason: str, entity_id: str) -> None:
        await self._log_event(
            event_type="Master Valve Closed",
            status="CRITICAL",
            target_mm=0.0,
            deducted_mm=0.0,
            runtime=0,
            notify_phone=True,
            message="master_valve_closed",
            params={"valve": entity_id, "reason": self._master_reason_text(reason)},
            level=LEVEL_WARNING,
            always_notify=True,  # water may be running where it should not: even with Notifications off
        )

    def _master_reason_text(self, reason: str) -> str:
        return self._msg(f"notify.master_valve_reason.{reason}", valve=self.valve_entity or "")

    @property
    def flow_meter_entity(self) -> str | None:
        """Optional cumulative-volume sensor (e.g. a pulse flow meter).
        When set, backs the "Last Cycle Water Delivered" diagnostic and a
        no-flow-detected check that can substitute for the pump-power audit
        when no pump-power sensor is configured."""
        return self.entry.options.get(CONF_FLOW_METER_ENTITY, self.entry.data.get(CONF_FLOW_METER_ENTITY))

    @property
    def soil_moisture_entity(self) -> str | None:
        """Optional % soil-moisture sensor -- see const.py's
        CONF_SOIL_MOISTURE_ENTITY comment and run_routine_irrigation's
        dry/wet threshold gate."""
        return self.entry.options.get(CONF_SOIL_MOISTURE_ENTITY, self.entry.data.get(CONF_SOIL_MOISTURE_ENTITY))

    @property
    def soil_type(self) -> str:
        """The live dashboard select (select.py) can override this without
        touching the config entry at all -- checked first so it always wins
        once set, with no reload required. None (never touched, the default)
        falls through to the config-flow/options value exactly as before."""
        override = self.store.state.soil_type_override
        if override is not None:
            return override
        return self.entry.options.get(CONF_SOIL_TYPE, self.entry.data.get(CONF_SOIL_TYPE, DEFAULT_SOIL_TYPE))

    @property
    def drainage(self) -> str:
        """Live select (select.py) first, like soil_type."""
        override = self.store.state.drainage_override
        if override is not None:
            return override
        return self.entry.options.get(CONF_DRAINAGE, self.entry.data.get(CONF_DRAINAGE, DEFAULT_DRAINAGE))

    @property
    def slope(self) -> str:
        """Live select (select.py) first, like soil_type."""
        override = self.store.state.slope_override
        if override is not None:
            return override
        return self.entry.options.get(CONF_SLOPE, self.entry.data.get(CONF_SLOPE, DEFAULT_SLOPE))

    @property
    def site(self) -> tuple[str, str, str]:
        """(soil, drainage, slope): what splits a watering into pulses
        (calculations.soil_pulse_count)."""
        return self.soil_type, self.drainage, self.slope

    async def async_soil_changed(self, soil_type: bool = False) -> None:
        """Soil type or drainage was picked or changed: the soak between
        pulses follows it, and a new soil type sets the root zone's water-holding
        capacity (the person can still move the sliders after)."""
        minutes = calc.soak_minutes(self.soil_type, self.drainage)
        for key in ("routine_pulse_rest_minutes", "deep_soak_pulse_rest_minutes"):
            entity = self.numbers.get(key)
            if entity is not None:
                await entity.async_set_metric_value(minutes)
        holding = self.numbers.get("soil_holding_mm_per_m")  # 1.8: the root zone's soil
        if soil_type and holding is not None:
            await holding.async_set_metric_value(SOIL_HOLDING_MM_PER_M.get(self.soil_type, SOIL_HOLDING_MM_PER_M[DEFAULT_SOIL_TYPE]))

    async def async_method_changed(self) -> None:
        """At each start: when the irrigation method changed in Configure, the root zone's Wetted
        Share follows it (1.8). A zone seen for the first time keeps what it has."""
        state = self.store.state
        method = self.irrigation_method
        if state.wetted_method == method:
            return
        entity = self.numbers.get("wetted_area_pct")
        if state.wetted_method is not None and entity is not None:
            await entity.async_set_metric_value(WETTED_SHARE_BY_METHOD.get(method, 100.0))
        wind = self.numbers.get("wind_hold_kmh")
        if state.wetted_method is not None and wind is not None and method in WIND_HOLD_SEED_KMH and not self.number("wind_hold_kmh"):
            await wind.async_set_metric_value(WIND_HOLD_SEED_KMH[method])  # never over a limit already chosen
        state.wetted_method = method
        await self.store.async_save()

    @property
    def irrigation_method(self) -> str:
        return self.entry.options.get(
            CONF_IRRIGATION_METHOD, self.entry.data.get(CONF_IRRIGATION_METHOD, DEFAULT_IRRIGATION_METHOD)
        )

    @property
    def growth_ramp_profile(self) -> str:
        """Same live-override pattern as soil_type: select.py's growth-ramp-
        profile select can override this without a config-entry reload."""
        override = self.store.state.growth_ramp_profile_override
        if override is not None:
            return override
        return self.entry.options.get(
            CONF_GROWTH_RAMP_PROFILE, self.entry.data.get(CONF_GROWTH_RAMP_PROFILE, DEFAULT_GROWTH_RAMP_PROFILE)
        )

    @property
    def notify_entity(self) -> str | None:
        return self._area_value(CONF_NOTIFY_ENTITY)

    @property
    def weather_entity(self) -> str | None:
        if not self.is_outdoor:
            return None  # a roof: the outdoor forecast doesn't apply
        return self._area_value(CONF_WEATHER_ENTITY)

    @property
    def humidity_entity(self) -> str | None:
        """FAO-56 humidity: outside, the area's or zone's sensor; under a roof, the inside one."""
        return self._area_value(CONF_HUMIDITY_ENTITY) if self.is_outdoor else self.inside_humidity_entity

    @property
    def wind_entity(self) -> str | None:
        return self._area_value(CONF_WIND_ENTITY) if self.is_outdoor else None  # a roof: near still air

    @property
    def rain_sensor_entity(self) -> str | None:
        """A binary rain sensor (1.8), outdoors only: the zone's own, else its area's."""
        return self._area_value(CONF_RAIN_SENSOR_ENTITY) if self.is_outdoor else None

    @property
    def rain_sensor_inverted(self) -> bool:
        """The sensor reads on = dry. The flag belongs with the sensor: the zone's own sensor
        takes the zone's flag, the area's takes the area's."""
        if self._own_value(CONF_RAIN_SENSOR_ENTITY):
            return bool(self._own_value(CONF_RAIN_SENSOR_INVERTED))
        area = self.area
        return bool(area.option(CONF_RAIN_SENSOR_INVERTED)) if area is not None else False

    @property
    def solar_entity(self) -> str | None:
        """FAO-56 sunshine: outside, the solar sensor; under a roof, the light sensor (W/m2 or lux)."""
        return self._area_value(CONF_SOLAR_ENTITY) if self.is_outdoor else self.light_entity

    @property
    def csv_path(self) -> str:
        return self.entry.options.get(CONF_CSV_PATH, self.entry.data.get(CONF_CSV_PATH))

    @property
    def deep_soak_enabled(self) -> bool:
        """False means this zone's deep-soak cycle is turned off entirely --
        see run_deep_soak()'s gate. Default True (not False) so an existing
        zone from before this field existed keeps running deep soak exactly
        as before; see const.py's CONF_DEEP_SOAK_ENABLED comment."""
        return self.entry.options.get(
            CONF_DEEP_SOAK_ENABLED, self.entry.data.get(CONF_DEEP_SOAK_ENABLED, DEFAULT_DEEP_SOAK_ENABLED)
        )

    @property
    def deep_soak_time(self) -> dt_time:
        return _parse_hms(
            self.entry.options.get(CONF_DEEP_SOAK_TIME, self.entry.data.get(CONF_DEEP_SOAK_TIME)) or DEFAULT_DEEP_SOAK_TIME
        )

    @property
    def routine_time(self) -> dt_time:
        return _parse_hms(
            self.entry.options.get(CONF_ROUTINE_TIME, self.entry.data.get(CONF_ROUTINE_TIME)) or DEFAULT_ROUTINE_TIME
        )

    @property
    def summary_time(self) -> dt_time:
        """When this zone's weekly summary is sent on its chosen day (asked at setup)."""
        return _parse_hms(
            self.entry.options.get(CONF_SUMMARY_TIME, self.entry.data.get(CONF_SUMMARY_TIME)) or DEFAULT_SUMMARY_TIME
        )

    @property
    def fertilize_time(self) -> dt_time:
        """When the fertilizing reminder is sent on the due date (asked at setup)."""
        return _parse_hms(
            self.entry.options.get(CONF_FERTILIZE_TIME, self.entry.data.get(CONF_FERTILIZE_TIME))
            or DEFAULT_FERTILIZE_TIME
        )

    def schedule_summary(self) -> dict[str, Any]:
        """When the routine watering and the deep soak start (a clock time, or
        sunrise/sunset plus an offset), for the card's Watering time popup."""
        return {
            "routine_time": self.routine_time.strftime("%H:%M"),
            "routine_sun_mode": self.routine_sun_mode,
            "routine_sun_offset_minutes": self.routine_sun_offset_minutes,
            "deep_soak_enabled": bool(self.deep_soak_enabled),
            "deep_soak_time": self.deep_soak_time.strftime("%H:%M"),
            "deep_soak_sun_mode": self.deep_soak_sun_mode,
            "deep_soak_sun_offset_minutes": self.deep_soak_sun_offset_minutes,
        }

    @property
    def deep_soak_sun_mode(self) -> str:
        return self.entry.options.get(
            CONF_DEEP_SOAK_SUN_MODE, self.entry.data.get(CONF_DEEP_SOAK_SUN_MODE, DEFAULT_SUN_MODE)
        )

    @property
    def deep_soak_sun_offset_minutes(self) -> float:
        return float(
            self.entry.options.get(
                CONF_DEEP_SOAK_SUN_OFFSET_MINUTES,
                self.entry.data.get(CONF_DEEP_SOAK_SUN_OFFSET_MINUTES, DEFAULT_SUN_OFFSET_MINUTES),
            )
        )

    @property
    def routine_sun_mode(self) -> str:
        return self.entry.options.get(
            CONF_ROUTINE_SUN_MODE, self.entry.data.get(CONF_ROUTINE_SUN_MODE, DEFAULT_SUN_MODE)
        )

    @property
    def routine_sun_offset_minutes(self) -> float:
        return float(
            self.entry.options.get(
                CONF_ROUTINE_SUN_OFFSET_MINUTES,
                self.entry.data.get(CONF_ROUTINE_SUN_OFFSET_MINUTES, DEFAULT_SUN_OFFSET_MINUTES),
            )
        )

    @property
    def imperial(self) -> bool:
        """Whether this zone shows imperial units (see units.py) -- its own
        Units option, or Home Assistant's unit system when set to follow it."""
        choice = self.entry.options.get(CONF_UNIT_SYSTEM, self.entry.data.get(CONF_UNIT_SYSTEM, units.UNIT_SYSTEM_AUTO))
        if choice == units.UNIT_SYSTEM_IMPERIAL:
            return True
        if choice == units.UNIT_SYSTEM_METRIC:
            return False
        return self.hass.config.units.temperature_unit == UnitOfTemperature.FAHRENHEIT

    def number(self, key: str) -> float:
        entity = self.numbers.get(key)
        value = getattr(entity, "metric_value", None) if entity is not None else None
        if value is not None:
            return float(value)
        return NUMBER_DEFAULTS[key]

    def fallback_temp(self) -> float | None:
        """The Fallback / Manual Temperature, or None while it has no value
        (only on a zone whose cool threshold isn't below its hot one -- see
        _seed_fallback_temp); None means the normal tier."""
        entity = self.numbers.get("fallback_temp")
        value = getattr(entity, "metric_value", None) if entity is not None else None
        return float(value) if value is not None else None

    def register_number(self, key: str, entity: Any) -> None:
        self.numbers[key] = entity
        # The fallback's own registration happens inside its
        # async_added_to_hass, whose state is written right after.
        self._seed_fallback_temp(write_state=key != "fallback_temp")

    def _seed_fallback_temp(self, write_state: bool = True) -> None:
        """A zone from before the fallback slider existed gets it set once,
        to the middle of its own cool/hot band -- the normal tier it always
        fell back to. From then on it is a normal slider value (restored
        across restarts, not moved by later threshold changes). A zone
        whose cool threshold isn't below hot has no normal band to aim for:
        it stays unset, which means the normal tier."""
        fallback = self.numbers.get("fallback_temp")
        hot = self.numbers.get("hot_temp_threshold")
        cool = self.numbers.get("cool_temp_threshold")
        if fallback is None or hot is None or cool is None or fallback.metric_value is not None:
            return
        hot_c = self.number("hot_temp_threshold")
        cool_c = self.number("cool_temp_threshold")
        if cool_c >= hot_c:
            return
        fallback.metric_value = (hot_c + cool_c) / 2
        if write_state and getattr(fallback, "hass", None) is not None:
            fallback.async_write_ha_state()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def async_setup(self) -> None:
        # When this zone started up -- the restart safety check must only
        # ever clear a lock that was set BEFORE this, i.e. left over from
        # before the restart (see _on_startup).
        self._setup_ts = dt_util.utcnow().timestamp()
        # Whether the area's sensors were there when this zone started: an area
        # that loads later starts the zone again (__init__._async_setup_area).
        self.had_area_at_setup = self.area is not None or not self.area_entry_id
        await messages.async_setup(self.hass)
        self._crop_seasons = await async_crop_seasons(self.hass)
        await self.store.async_load()
        state = self.store.state
        # A zone made from another zone or a preset starts with its saved-state
        # settings (the rest went into the entry and the sliders at setup).
        start_state = self.entry.data.get(CONF_START_STATE)
        if isinstance(start_state, dict) and not state.initial_applied:
            for key, value in start_state.items():
                if hasattr(state, key):
                    setattr(state, key, value)
            state.initial_applied = True
            await self.store.async_save()
        if state.paused:
            self._paused_event.set()
            self._schedule_resume()
        # Repairs: checked hourly, and a few minutes after startup (once
        # other integrations' entities have had time to appear).
        self._unsubs.append(
            async_track_time_interval(
                self.hass, self._check_issues, timedelta(seconds=REPAIR_CHECK_INTERVAL_SECONDS)
            )
        )
        self._unsubs.append(async_call_later(self.hass, REPAIR_FIRST_CHECK_SECONDS, self._check_issues))
        # Rain that already covers the next routine watering counts as the watering.
        self._unsubs.append(async_track_time_interval(self.hass, self._on_rain_credit_check, timedelta(hours=1)))
        # ...and once a few minutes after a start, so a restart does not leave rain that fell meanwhile waiting an hour.
        self._unsubs.append(async_call_later(self.hass, RAIN_CREDIT_FIRST_CHECK_SECONDS, self._on_rain_credit_check))
        issues.async_prune(self)  # e.g. a sensor just removed from the zone
        self._resume_hold_wait()

        # Seed the rain window baseline from the counter's current value
        # *before* anything else touches the tracker, so a fresh install (or
        # a restart with no persisted samples yet) has a sane baseline from
        # the first moment rather than momentarily reading 0.0. Skipped
        # entirely when no rain gauge is configured -- the tracker simply
        # stays empty, and rain_windows()/today_rain_mm() already return
        # 0.0 for an empty tracker (the correct "assume no rain" fallback).
        self._reset_rain_if_source_changed()
        if self.rain_counter_entity:
            counter_state = self.hass.states.get(self.rain_counter_entity)
            if counter_state is not None:
                self._sync_rain_from_counter_state(counter_state, seed_only=True)

        if not self.outdoor_temp_entity and any(v is not None for v in state.peak_temp_day_history_c):
            # No sensor, so nothing on record is a real reading (before
            # 1.4.2 missing days were filled with a made-up 30C); clear it so
            # a sensor added later starts from real data only.
            state.peak_temp_day_history_c = [None, None, None]
            state.min_temp_day_history_c = [None, None, None]
            await self.store.async_save()

        # FAO-56 readings stopped holding when Home Assistant stopped (a clean stop paused them
        # already; after a crash, at the last heartbeat).
        now_ts = dt_util.utcnow().timestamp()
        self._pause_et0_inputs(min(state.last_alive_ts or now_ts, now_ts))

        if state.today_date_iso != dt_util.now().date().isoformat():
            self._start_new_day()
            await self.store.async_save()

        if state.lock_on and state.lock_set_ts:
            self._schedule_stale_lock_watchdog(state.lock_set_ts)
        if state.abort_on:
            self._abort_event.set()

        if self.has_valve:  # a climate-only zone never waters on a schedule
            self._unsubs.append(
                self._track_schedule(self.deep_soak_sun_mode, self.deep_soak_sun_offset_minutes, self.deep_soak_time, self._on_deep_soak_time)
            )
            self._unsubs.append(
                self._track_schedule(self.routine_sun_mode, self.routine_sun_offset_minutes, self.routine_time, self._on_routine_time)
            )
        shift_time = _parse_hms(DAILY_SHIFT_TIME)
        self._unsubs.append(
            async_track_time_change(
                self.hass,
                self._on_daily_shift,
                hour=shift_time.hour,
                minute=shift_time.minute,
                second=shift_time.second,
            )
        )
        if self.has_valve:
            self._unsubs.append(
                # An OpenSprinkler station is read from its Station Running sensor, which may be enabled or
                # re-created after setup: listen to both and let the handler take only the current one.
                async_track_state_change_event(
                    self.hass,
                    list(dict.fromkeys([self.valve_entity, zone_valve.state_entity(self.hass, self.valve_entity)])),
                    self._on_valve_state_change,
                )
            )
            # A valve that is already open when ZoneFlow starts (restored "on"
            # after a restart mid-cycle) never produces an "on" state change for
            # the listener above to see, so arm the stuck-valve watchdog for it
            # here, from when it actually turned on.
            valve_now = zone_valve.get_state(self.hass, self.valve_entity)
            if zone_valve.is_open(valve_now):
                self._arm_valve_stuck_watchdog(valve_now.last_changed)
        et0_entities = list(self._et0_inputs())
        if et0_entities:
            self._unsubs.append(async_track_state_change_event(self.hass, et0_entities, self._on_et0_input_change))
            self._seed_et0_inputs()
        self._unsubs.append(async_track_time_interval(self.hass, self._on_heartbeat, timedelta(minutes=10)))
        if self.rain_sensor_entity:
            self._unsubs.append(
                async_track_state_change_event(self.hass, [self.rain_sensor_entity], self._on_rain_sensor_change)
            )
            # A wet spell over a restart: counted up to the last heartbeat, then from now.
            self._count_sensor_rain(now_ts, until_ts=state.last_alive_ts or now_ts)
        if self.rain_counter_entity:
            self._unsubs.append(
                async_track_state_change_event(
                    self.hass, [self.rain_counter_entity], self._on_rain_counter_change
                )
            )
            if self.rain_source_type in (RAIN_SOURCE_RATE, RAIN_SOURCE_AMOUNT) and EVENT_STATE_REPORTED is not None:
                # A steady reading (0.2 mm again, 6 mm/h again) is no state
                # change, only a "state reported": it is a reading all the same.
                rain_entity = self.rain_counter_entity
                self._unsubs.append(
                    self.hass.bus.async_listen(
                        EVENT_STATE_REPORTED,
                        self._on_rain_counter_change,
                        event_filter=callback(lambda data: data.get("entity_id") == rain_entity),
                    )
                )
        if self.outdoor_temp_entity:
            self._unsubs.append(
                async_track_state_change_event(
                    self.hass, [self.outdoor_temp_entity], self._on_outdoor_temp_change
                )
            )
        self._unsubs.append(
            async_track_time_change(self.hass, self._on_midnight, hour=0, minute=0, second=0)
        )
        self._unsubs.append(
            async_track_time_change(
                self.hass, self._on_fertilize_check,
                hour=self.fertilize_time.hour, minute=self.fertilize_time.minute, second=0,
            )
        )
        # Stop a running cycle when Home Assistant shuts down. A shutdown job
        # runs first thing, while the valve's own integration (Zigbee, MQTT,
        # ESPHome...) is still connected and can still close it.
        self._unsubs.append(self.hass.async_add_shutdown_job(HassJob(self._on_shutdown, "zoneflow shutdown")))

        # _on_startup deliberately sleeps for STARTUP_GRACE_SECONDS (2 minutes)
        # before doing anything, so Home Assistant's config entries are almost
        # always still set up while hass.is_running is already True (it flips
        # true at the start of the STARTING phase, not the end). Scheduling
        # that sleep as a normal tracked task -- via hass.async_create_task,
        # or by handing an async callback straight to
        # bus.async_listen_once -- makes HA's own end-of-startup
        # async_block_till_done() wait on it too, which produces a scary
        # "something is blocking the start up phase" warning (and the
        # equivalent on every config-entry reload) even though nothing is
        # actually wrong. entry.async_create_background_task keeps the delay
        # working exactly as before but explicitly outside that wait, and
        # also auto-cancels it if the entry is unloaded before the grace
        # period elapses.
        #
        # It must be a @callback: HA runs a plain (non-callback) sync
        # listener in a worker thread, where creating the task fails with
        # "loop is not the running loop" -- on a normal boot (ZoneFlow set up
        # before HA has started) that silently dropped this whole check.
        @callback
        def _schedule_on_startup(event=None) -> None:
            # A one-time listener removes itself when it fires; forget our
            # handle so unload doesn't try to remove it a second time (HA
            # logs "Unable to remove unknown job listener" if it does).
            self._startup_unsub = None
            self.entry.async_create_background_task(
                self.hass, self._on_startup(event), name=f"{DOMAIN}_on_startup_{self.entry.entry_id}"
            )

        if self.hass.is_running:
            _schedule_on_startup()
        else:
            self._startup_unsub = self.hass.bus.async_listen_once("homeassistant_start", _schedule_on_startup)
        await self.greenhouse.async_setup()

    async def async_unload(self) -> None:
        # A reload (saving the zone's settings, flipping its Deep Soak
        # switch, an update) or removal mid-cycle: stop the cycle here, with
        # the valve closed and the lock released, so the reloaded zone
        # starts clean instead of racing an unsupervised old cycle.
        await self._interrupt_cycle("the zone was reloaded")
        if (master := self._master()) is not None:
            master.forget(self)  # its run (if any) has released it above
        if self.plants is not None:
            await self.plants.async_unload()
        await self.greenhouse.async_unload()  # misters off first
        if self._startup_unsub is not None:
            self._startup_unsub()
            self._startup_unsub = None
        for unsub in self._unsubs:
            with contextlib.suppress(ValueError):  # a shutdown job that already ran
                unsub()
        self._unsubs.clear()
        if self._valve_stuck_cancel:
            self._valve_stuck_cancel()
        if self._power_loss_cancel:
            self._power_loss_cancel()
        if self._lock_stale_cancel:
            self._lock_stale_cancel()
        self._cancel_hold_wait()
        if self._resume_cancel is not None:
            self._resume_cancel()
            self._resume_cancel = None
        self._pause_et0_inputs(dt_util.utcnow().timestamp())
        # Write out anything only scheduled for saving (e.g. when a sensor
        # was first seen offline) -- once closed, a late save is dropped, and
        # the reloaded zone would load the state without it.
        await self.store.async_save()
        # Anything the old cycle does from here on must not overwrite the
        # state the reloaded zone has just loaded.
        self.store.closed = True

    async def _on_shutdown(self) -> None:
        self._pause_et0_inputs(dt_util.utcnow().timestamp())
        await self.store.async_save()
        await self.greenhouse.async_shutdown()
        # Home Assistant gives shutdown jobs 20 s in all, so a tighter budget.
        await self._interrupt_cycle(
            "Home Assistant is shutting down",
            wait_seconds=SHUTDOWN_STOP_TIMEOUT_SECONDS,
            confirm_seconds=SHUTDOWN_CONFIRM_SECONDS,
        )

    async def _interrupt_cycle(
        self,
        reason: str,
        *,
        wait_seconds: float = CYCLE_STOP_TIMEOUT_SECONDS,
        confirm_seconds: float = VALVE_CLOSE_CONFIRM_SECONDS,
    ) -> None:
        """Stops this zone for good (unload/reload or Home Assistant
        shutdown). A running cycle notices at once (the abort event wakes
        every wait inside it), closes its own valve while it still holds the
        pump, logs "<kind> Interrupted", and is not counted as a run -- the
        next scheduled run decides again. This waits for that, and for any
        other run still evaluating its gates, before the zone lets go, so
        nothing is left running unsupervised beside a reloaded zone.

        The lock is released only once the valve is confirmed closed. If it
        isn't, the lock stays, so the restart safety check (or, after a
        reload, the reloaded zone's) forces the valve off."""
        self._stopping = True
        self._abort_event.set()
        if self._runs:
            _LOGGER.warning("%s: stopping a running cycle because %s", self.entry.title, reason)
            if not await self._wait_idle(wait_seconds):
                # Stuck somewhere that doesn't wake (e.g. a valve service
                # call that never returns): cancel -- the cycle still closes
                # its valve on the way out.
                for task in list(self._runs):
                    task.cancel()
                await self._wait_idle(confirm_seconds)
        if self.store.state.lock_on and await self._valve_confirmed_closed(
            self.store.state.lock_valve or self.valve_entity, confirm_seconds
        ):
            await self._set_lock(False)

    async def _wait_idle(self, seconds: float) -> bool:
        try:
            async with asyncio.timeout(seconds):
                await self._idle.wait()
        except TimeoutError:
            return False
        return True

    # ------------------------------------------------------------------
    # Rain / temperature tracking
    # ------------------------------------------------------------------
    def _sync_rain_from_counter_state(self, new_state: State, seed_only: bool = False) -> None:
        state = self.store.state
        try:
            tips = float(new_state.state)
        except (TypeError, ValueError):
            return
        if not math.isfinite(tips):
            return
        source = self.rain_source_type
        if source != RAIN_SOURCE_TIPS:
            tips *= self._rain_unit_factor(new_state)  # inches -> mm
        if source in (RAIN_SOURCE_AMOUNT, RAIN_SOURCE_RATE) and tips > RAIN_MAX_PLAUSIBLE_JUMP_MM:
            _LOGGER.warning("%s: ignoring an impossible rain reading of %s from %s", self.entry.title, tips, self.rain_counter_entity)
            tips = 0.0
        now_ts = dt_util.utcnow().timestamp()
        if source == RAIN_SOURCE_AMOUNT:
            # Rain since the previous reading: every reading is new rain.
            total = state.rain_counter_total_tips or 0.0
            if not seed_only:
                total += max(tips, 0.0)
            state.rain_counter_total_tips = total
            state.rain_counter_last_tips = max(tips, 0.0)
        elif source == RAIN_SOURCE_RATE:
            # A rain rate (mm/h): add up rate x time since the last reading.
            rate = max(tips, 0.0)
            total = state.rain_counter_total_tips or 0.0
            if not seed_only and state.rain_rate_last_ts is not None and state.rain_rate_last_mm_h:
                gap = min(max(now_ts - state.rain_rate_last_ts, 0.0), RAIN_RATE_MAX_GAP_SECONDS)
                total += state.rain_rate_last_mm_h * gap / 3600
            state.rain_counter_total_tips = total
            state.rain_counter_last_tips = rate
            state.rain_rate_last_mm_h = rate
            state.rain_rate_last_ts = now_ts
        else:
            # The rain windows assume an ever-growing total; see
            # calc.track_tip_total for how resets and glitches are told apart.
            previous = state.rain_counter_last_tips
            if previous is not None and (tips - previous) * self._rain_mm_factor() > RAIN_MAX_PLAUSIBLE_JUMP_MM:
                # An upward jump no weather makes: no rain is counted for it, and the count carries on from here.
                _LOGGER.warning("%s: ignoring an impossible jump in %s (%s to %s)", self.entry.title, self.rain_counter_entity, previous, tips)
                state.rain_counter_last_tips = tips
                self.store.schedule_save()
                return
            self._track_rain_total(tips, now_ts)
        self._record_rain_sample(seed_only)

    def _track_rain_total(self, tips: float, now_ts: float) -> None:
        state = self.store.state
        (
            state.rain_counter_total_tips,
            state.rain_counter_last_tips,
            state.rain_counter_drop_from,
            state.rain_counter_drop_ts,
            state.rain_counter_since_drop_tips,
        ) = calc.track_tip_total(
            state.rain_counter_total_tips,
            state.rain_counter_last_tips,
            state.rain_counter_drop_from,
            state.rain_counter_drop_ts,
            state.rain_counter_since_drop_tips,
            tips,
            now_ts,
            0.5 if self.rain_source_type == RAIN_SOURCE_TOTAL else 0.0,
        )

    def _record_rain_sample(self, seed_only: bool) -> None:
        state = self.store.state
        self._align_rain_calibration()
        cumulative_mm = (state.rain_counter_total_tips or 0.0) * self._rain_mm_factor()
        tracker = state.rain_tracker()
        first_sample = not tracker.samples
        if not seed_only:
            if first_sample or cumulative_mm != tracker.latest_cumulative():
                # A repeated report of the same total adds no information: no sample, no write.
                tracker.record(dt_util.utcnow().timestamp(), cumulative_mm)
                state.save_rain_tracker(tracker)
                if first_sample:
                    state.rain_midnight_baseline_mm = cumulative_mm
                self.store.schedule_save()
            self._check_significant_rain()
        elif first_sample:
            tracker.record(dt_util.utcnow().timestamp(), cumulative_mm)
            state.save_rain_tracker(tracker)
            # Rain tracking starts here (a new zone, or a changed sensor): what
            # the sensor already held is no rain of today.
            state.rain_midnight_baseline_mm = cumulative_mm
        elif cumulative_mm > tracker.latest_cumulative() + 1e-9:
            # Rain that fell while Home Assistant was down, or while this zone was reloaded (1.8.3):
            # it counts from when ZoneFlow was last alive, not from the counter's next tip, so the
            # zone doesn't water a storm that already happened. Dated then (not "now"), so it is not
            # taken for rain falling this minute.
            now_ts = dt_util.utcnow().timestamp()
            when = min(max(state.last_alive_ts or 0.0, tracker.samples[-1][0]), now_ts)
            tracker.record(when, cumulative_mm)
            state.save_rain_tracker(tracker)
            self.store.schedule_save()
            self._check_significant_rain()

    def _align_rain_calibration(self) -> None:
        """The rain samples hold cumulative mm (tips x mm per tip). If the
        calibration changed since they were recorded -- the slider was moved,
        or a restart read the default before the saved value was restored --
        the next sample would jump by (all tips so far) x (the difference) and
        show up as rain that never fell. Rescale what is stored to the
        calibration now in use, so only real tips make rain."""
        state = self.store.state
        mm_per_tip = self._rain_mm_factor()
        old = state.rain_samples_mm_per_tip
        if old is None or old <= 0 or mm_per_tip <= 0:
            state.rain_samples_mm_per_tip = mm_per_tip if mm_per_tip > 0 else old
            return
        if abs(mm_per_tip - old) < 1e-9:
            return
        ratio = mm_per_tip / old
        tracker = state.rain_tracker()
        tracker.samples = [(ts, mm * ratio) for ts, mm in tracker.samples]
        state.save_rain_tracker(tracker)
        state.rain_midnight_baseline_mm *= ratio
        state.rain_samples_mm_per_tip = mm_per_tip

    @callback
    def _on_rain_counter_change(self, event: Event) -> None:
        new_state: State | None = event.data.get("new_state")
        if new_state is None:
            return
        old_state: State | None = event.data.get("old_state")
        if (
            self.rain_source_type == RAIN_SOURCE_AMOUNT
            and old_state is not None
            and old_state.state == new_state.state
        ):
            return  # only an attribute changed: not a new reading (a repeat comes as a state report)
        self._sync_rain_from_counter_state(new_state)

    def _rain_threshold_checks(self) -> dict[str, tuple[float, float]]:
        """The rain in each window and the Dry-Down Rain Threshold it is held against."""
        windows = self.rain_windows()
        return {
            "24h": (windows["24h"], self.number("drydown_rain_24h_mm")),
            "4d": (windows["4d"], self.number("drydown_rain_4d_mm")),
            "7d": (windows["7d"], self.number("drydown_rain_7d_mm")),
        }

    def _resync_rain_flags(self) -> None:
        """A Dry-Down Rain Threshold was moved: note which windows are over
        their threshold now, without calling it a new storm. Otherwise rain
        that fell days ago would count as heavy rain "now" the next time the
        rain is checked, restart the dry-down holdoff and send an alert."""
        state = self.store.state
        for key, (value, threshold) in self._rain_threshold_checks().items():
            state.rain_threshold_flags[key] = value > threshold
        self.hass.async_create_task(self.store.async_save())

    def _restart_drydown_on_more_rain(self, now_ts: float) -> bool:
        """1.7.9: at least "Dry-Down Restarts After More Rain" has fallen within 24 hours after
        the dry-down started (or restarted): the soil got wet again, so the holdoff starts over
        from now. Quiet: no alert, the Status and Why? show the new end. Counting restarts
        from now, so it takes that much again. Later rain, once those 24 hours and the routine
        hold are over, does not bring a dry-down back."""
        mm = self.number("drydown_restart_rain_mm")
        started = self.store.state.last_significant_rain_ts
        if mm <= 0 or started is None:
            return False
        window = min(86400.0, self.number("routine_drydown_days") * 86400)
        if not 0 <= now_ts - started <= window:
            return False
        fallen = self.rain_since(max(started, self.store.state.drydown_counted_from_ts or 0.0))
        if fallen < mm:
            return False
        self.store.state.last_significant_rain_ts = now_ts
        _LOGGER.info("%s: %.1f mm more rain while drying out; the dry-down starts over", self.entry.title, fallen)
        return True

    def _check_significant_rain(self) -> None:
        """Port of avocado_significant_rain_logger (edge-triggered). Reads
        the combined rain (gauge and manual), so heavy rain entered by hand
        restarts the dry-down too."""
        now_ts = dt_util.utcnow().timestamp()
        checks = self._rain_threshold_checks()
        state = self.store.state
        fired = False
        for key, (value, threshold) in checks.items():
            was_above = state.rain_threshold_flags.get(key, False)
            is_above = value > threshold
            state.rain_threshold_flags[key] = is_above
            if is_above and not was_above:
                fired = True
        if not fired and self._restart_drydown_on_more_rain(now_ts):
            self.hass.async_create_task(self.store.async_save())
            return
        if fired:
            # Every threshold crossing restarts the drydown holdoff from now,
            # but one storm crossing several thresholds (24h, then 4-day,
            # then 7-day) only alerts once: no second log/phone message
            # within 24 hours of the last ALERT (timed from the alert itself,
            # so suppressed crossings can't keep extending the quiet period,
            # and editing the Last Significant Rain date can't hide one).
            state.last_significant_rain_ts = now_ts
            last_alert = state.last_significant_rain_alert_ts
            if last_alert is not None and now_ts - last_alert < SIGNIFICANT_RAIN_ALERT_QUIET_SECONDS:
                self.hass.async_create_task(self.store.async_save())
                _LOGGER.info("ZoneFlow: another heavy-rain threshold crossed in the same storm; holdoff restarted, no second alert")
                return
            state.last_significant_rain_alert_ts = now_ts
            self.hass.async_create_task(self.store.async_save())
            r24 = checks["24h"][0]
            r4d = checks["4d"][0]
            r7d = checks["7d"][0]
            self.hass.async_create_task(
                self._log_event(
                    event_type="Significant Rain",
                    status="Triggered",
                    target_mm=0.0,
                    deducted_mm=0.0,
                    runtime=0,
                    notify_phone=True,
                    message="heavy_rain",
                    params={"rain_24h": units.depth_text(r24, self.imperial)},
                    extra_log=f"Heavy rain recorded (24h: {r24:.1f}mm, 4d: {r4d:.1f}mm, 7d: {r7d:.1f}mm). Dry-down timer updated.",
                )
            )

    def _start_new_day(self, seed_temp: float | None = None) -> None:
        """Roll today's bookkeeping over: fresh peak-temp tracking and a new
        midnight rain baseline. Normally driven by `_on_midnight` (mirrors
        the trigger-based template sensor's `id: reset` branch at 00:00:00);
        also called defensively from `_on_outdoor_temp_change` and
        `async_setup` in case a midnight tick was missed (HA was restarting,
        etc.)."""
        state = self.store.state
        self._shift_missed_days()
        self._reset_et0_inputs(dt_util.start_of_local_day().timestamp())
        state.today_date_iso = dt_util.now().date().isoformat()
        state.today_peak_temp_c = seed_temp
        state.today_min_temp_c = seed_temp
        state.rain_midnight_baseline_mm = state.rain_tracker().latest_cumulative()
        state.today_runtime_minutes = 0.0
        self.judge_skip_journal()

    def _rain_between_mm(self, start_ts: float, end_ts: float) -> float:
        """Rain between two times from every source, the higher one (as today_rain_mm)."""
        state = self.store.state
        gauge = state.rain_tracker().sum_between_mm(start_ts, end_ts)
        source = self._wu()
        manual = state.manual_rain_tracker().sum_between_mm(start_ts, end_ts) if state.manual_rain_samples else 0.0
        wu = source.sum_between(start_ts, end_ts) if source is not None else 0.0
        estimate = self._sensor_rain()
        sensor = estimate.sum_between_mm(start_ts, end_ts) if estimate is not None else 0.0
        return max(gauge, manual, wu, sensor)

    # ------------------------------------------------------------------
    # Rain from the rain sensor's wet time (1.8): for a zone with no rain gauge and no Weather
    # Underground, Rain Sensor Rain Rate x the hours it reads wet, added as it goes.
    # ------------------------------------------------------------------
    @property
    def rain_estimate_active(self) -> bool:
        return (
            bool(self.rain_sensor_entity) and not self.rain_counter_entity and not self.uses_wu
            and self.number("rain_sensor_mm_per_hour") > 0
        )

    def _sensor_rain(self):
        """The estimated rain, or None while the zone doesn't estimate (a gauge or Weather
        Underground measures it; then what was estimated before stops counting)."""
        state = self.store.state
        return state.sensor_rain_tracker() if state.sensor_rain_samples and self.rain_estimate_active else None

    def _count_sensor_rain(self, now_ts: float, until_ts: float | None = None) -> None:
        """Add the rain of the wet time since the last count (until `until_ts`: after a restart, the
        last heartbeat before it, as nothing is known of the time Home Assistant was down), then
        start counting again from now if the sensor still reads wet. Called on each change of the
        sensor and every heartbeat, so a wet spell adds up in steps of at most ten minutes. A sensor
        that is stuck or unreadable adds nothing; no day gets more than RAIN_SENSOR_ESTIMATE_MAX_MM_DAY."""
        state = self.store.state
        if not self.rain_estimate_active:
            state.rain_sensor_wet_since = None
            return
        since = state.rain_sensor_wet_since
        end = now_ts if until_ts is None else min(until_ts, now_ts)
        added = 0.0
        if since is not None and end > since:
            tracker = state.sensor_rain_tracker()
            day_start = dt_util.start_of_local_day(dt_util.as_local(dt_util.utc_from_timestamp(end))).timestamp()
            room = max(RAIN_SENSOR_ESTIMATE_MAX_MM_DAY - tracker.sum_between_mm(day_start, end), 0.0)
            added = min((end - since) / 3600.0 * self.number("rain_sensor_mm_per_hour"), room)
            if added > 0:
                if not tracker.samples or tracker.samples[-1][0] < since:
                    tracker.record(since, tracker.latest_cumulative())  # where this rain starts
                tracker.record(end, tracker.latest_cumulative() + added)
                state.save_sensor_rain_tracker(tracker)
        state.rain_sensor_wet_since = now_ts if self.rain_sensor_wet() else None
        if added > 0:
            self._check_significant_rain()
        self.store.schedule_save()

    @callback
    def _on_rain_sensor_change(self, event: Event) -> None:
        self._track_rain_sensor_wet()
        self._count_sensor_rain(dt_util.utcnow().timestamp())

    def _shift_missed_days(self) -> None:
        """The day the open bucket belongs to has ended without the 23:59:50 shift (Home Assistant
        was down then): close that day, and any whole day after it, into the day histories now, so
        its rain and temperatures are not lost. Days with no record count as no reading, no rain."""
        state = self.store.state
        try:
            first = dt_util.parse_date(state.today_date_iso or "")
        except (TypeError, ValueError):
            first = None
        today = dt_util.now().date()
        if first is None or first >= today:
            return
        days = [first + timedelta(days=i) for i in range((today - first).days)]
        for day in days[-RAIN_HISTORY_DEPTH_DAYS:]:
            if day.isoformat() == state.last_shift_date_iso:
                continue  # that day was closed on time
            start = dt_util.start_of_local_day(day).timestamp()
            end = dt_util.start_of_local_day(day + timedelta(days=1)).timestamp()
            own = day == first  # only the open bucket holds that day's temperatures
            state.peak_temp_day_history_c = [state.today_peak_temp_c if own else None, *state.peak_temp_day_history_c[:2]]
            state.min_temp_day_history_c = [state.today_min_temp_c if own else None, *state.min_temp_day_history_c[:2]]
            state.rain_day_history_mm = [self._rain_between_mm(start, end), *state.rain_day_history_mm[:9]]
            state.last_shift_date_iso = day.isoformat()
            self._close_et0_day(day, end, has_record=own)

    # ------------------------------------------------------------------
    # FAO-56 inputs (1.8): each climate reading is aggregated over the local day, time-weighted,
    # and each completed day is closed into et0_day_history with where every input came from.
    # ------------------------------------------------------------------
    def _et0_inputs(self) -> dict[str, list[str]]:
        """Entity -> the day aggregates its readings go to."""
        inputs: dict[str, list[str]] = {}
        for key, entity in (("humidity", self.humidity_entity), ("wind", self.wind_entity), ("solar", self.solar_entity)):
            if entity:
                inputs.setdefault(entity, []).append(key)
        if self.weather_entity:
            inputs.setdefault(self.weather_entity, []).extend(["weather_humidity", "weather_wind"])
        if self.outdoor_temp_entity:
            inputs.setdefault(self.outdoor_temp_entity, []).append("temperature")  # for the coverage rule only
        return inputs

    def _aggregate(self, key: str) -> DayAggregate:
        agg = DayAggregate.from_dict(self.store.state.day_aggregates.get(key))
        if not agg.start_ts:
            agg.reset(dt_util.start_of_local_day().timestamp())
        return agg

    def _put_aggregate(self, key: str, agg: DayAggregate) -> None:
        self.store.state.day_aggregates[key] = agg.as_dict()

    @staticmethod
    def _et0_reading(key: str, state: State | None) -> float | None:
        """A reading in FAO-56's units (%, m/s, W/m2), or None when it can't be read."""
        if state is None or state.state in ("unavailable", "unknown"):
            return None
        if key == "temperature":
            temp = _state_temp_c(state)
            return temp if calc.plausible_temp(temp) else None
        try:
            if key == "weather_humidity":
                value = float(state.attributes["humidity"])
                return value if 0 <= value <= 100 else None
            if key == "weather_wind":
                speed = float(state.attributes["wind_speed"])
                unit = state.attributes.get("wind_speed_unit") or "km/h"
                return _plausible_wind(SpeedConverter.convert(speed, unit, "m/s")) if speed >= 0 else None
            value = float(state.state)
            unit = state.attributes.get("unit_of_measurement")
            if key == "humidity":
                return value if 0 <= value <= 100 else None
            if key == "wind":
                return _plausible_wind(SpeedConverter.convert(value, unit or "m/s", "m/s")) if value >= 0 else None
            if key == "solar":
                if unit in ("lx", "lux"):
                    value /= fao56.LUX_PER_W_M2  # daylight; grow lights are rougher
                elif unit not in (None, "W/m\u00b2", "W/m2"):
                    return None  # not an irradiance
                return value if 0 <= value <= 1500 else None
        except (KeyError, TypeError, ValueError, HomeAssistantError):
            return None
        return None

    @callback
    def _on_et0_input_change(self, event: Event) -> None:
        entity_id = event.data.get("entity_id")
        new_state: State | None = event.data.get("new_state")
        keys = self._et0_inputs().get(entity_id, [])
        if not keys:
            return
        ts = dt_util.utcnow().timestamp()
        for key in keys:
            agg = self._aggregate(key)
            agg.add(ts, self._et0_reading(key, new_state))
            self._put_aggregate(key, agg)
        # No save here: a station reporting every few seconds would write the whole state each
        # time. The 10-minute heartbeat saves the aggregates, and coverage after a crash ends at
        # the last heartbeat anyway.

    def _pause_et0_inputs(self, ts: float) -> None:
        """Readings stop holding at `ts`: Home Assistant stopped, or crashed after its last heartbeat."""
        for key in list(self.store.state.day_aggregates):
            agg = self._aggregate(key)
            agg.pause(max(ts, agg.last_ts or 0.0))
            self._put_aggregate(key, agg)

    def _seed_et0_inputs(self) -> None:
        ts = dt_util.utcnow().timestamp()
        source = self.hass.data.get(WU_DATA_KEY)
        if self.uses_wu_climate and (reading := source.fresh_climate(ts)) is not None:
            self.on_wu_climate(reading, ts)  # the poller's latest, until its next poll
        for entity_id, keys in self._et0_inputs().items():
            state = self.hass.states.get(entity_id)
            for key in keys:
                agg = self._aggregate(key)
                agg.add(ts, self._et0_reading(key, state))
                self._put_aggregate(key, agg)

    @callback
    def _on_heartbeat(self, now) -> None:
        self.store.state.last_alive_ts = dt_util.utcnow().timestamp()
        if self.rain_sensor_entity:
            self._track_rain_sensor_wet()
            self._count_sensor_rain(self.store.state.last_alive_ts)
        self._end_stale_wu_climate(self.store.state.last_alive_ts)
        self.store.schedule_save()

    def _reset_et0_inputs(self, start_ts: float) -> None:
        for key in list(self.store.state.day_aggregates):
            agg = self._aggregate(key)
            agg.reset(start_ts)
            self._put_aggregate(key, agg)

    def _fao56_settings(self) -> dict[str, float]:
        """What an input without a sensor falls back on: the zone's site options."""
        options = {**self.entry.data, **self.entry.options}
        exposure = options.get(CONF_WIND_EXPOSURE) or DEFAULT_WIND_EXPOSURE
        try:
            height = float(options.get(CONF_WIND_SENSOR_HEIGHT_M) or DEFAULT_WIND_SENSOR_HEIGHT_M)
        except (TypeError, ValueError):
            height = DEFAULT_WIND_SENSOR_HEIGHT_M
        if not self.is_outdoor:
            # Under a roof (FAO-56 assumes open grass): near still air, sunshine through glass.
            return {"default_wind": fao56.INDOOR_WIND_2M, "k0": fao56.K0_HUMID, "krs": fao56.KRS_INLAND,
                    "wind_height_m": 2.0, "solar_factor": fao56.GLAZING_TRANSMISSION}
        return {
            "default_wind": WIND_EXPOSURE_M_S.get(exposure, fao56.DEFAULT_WIND_2M),
            "k0": fao56.K0_DRY if options.get(CONF_CLIMATE_DRYNESS) == "dry" else fao56.K0_HUMID,
            "krs": fao56.KRS_COASTAL if options.get(CONF_COASTAL) else fao56.KRS_INLAND,
            "wind_height_m": height,
            "solar_factor": 1.0,
        }

    def _close_et0_day(self, day, end_ts: float, *, has_record: bool = True) -> None:
        """Close `day` (a local date ending at `end_ts`) into et0_day_history."""
        state = self.store.state
        summaries = {}
        if has_record:
            for key in list(state.day_aggregates):
                agg = self._aggregate(key)
                summaries[key] = agg.close(end_ts)
                self._put_aggregate(key, agg)
        t_min = state.today_min_temp_c if has_record else None
        t_max = state.today_peak_temp_c if has_record else None
        temperature = summaries.get("temperature")
        if temperature is not None and not temperature.usable:
            t_min = t_max = None  # a day with hours of readings missing has a too-narrow range: no ET0
        entry: dict[str, Any] = {"date": day.isoformat(), "et0": None, "sources": {}}
        if calc.plausible_temp(t_min) and calc.plausible_temp(t_max):  # a glitch (85 C) must not set the dose
            settings = self._fao56_settings()
            rh_min = rh_max = rh_mean = wind = rs = None
            humidity_source = wind_source = None
            hum = summaries.get("humidity")
            weather_hum = summaries.get("weather_humidity")
            # Borrowed from the Weather Underground stations (1.8): the last choice before an estimate.
            wu_hum, wu_win, wu_sol = (summaries.get(k) for k in ("wu_humidity", "wu_wind", "wu_solar"))
            solar_source = None
            if hum is not None and hum.usable:
                rh_min, rh_max = hum.minimum, hum.maximum
            elif weather_hum is not None and weather_hum.usable:
                rh_mean, humidity_source = weather_hum.mean, "weather"
            elif wu_hum is not None and wu_hum.usable:
                rh_min, rh_max, humidity_source = wu_hum.minimum, wu_hum.maximum, "wu"
            win = summaries.get("wind")
            weather_win = summaries.get("weather_wind")
            if win is not None and win.usable:
                wind = fao56.wind_to_2m(win.mean, settings["wind_height_m"])
            elif weather_win is not None and weather_win.usable:
                wind, wind_source = fao56.wind_to_2m(weather_win.mean, 10.0), "weather"  # weather services: 10 m
            elif wu_win is not None and wu_win.usable:
                # A station's anemometer height is not reported: the zone's Wind Sensor Height is used.
                wind, wind_source = fao56.wind_to_2m(wu_win.mean, settings["wind_height_m"]), "wu"
            sol = summaries.get("solar")
            day_of_year = day.timetuple().tm_yday
            daylight_s = fao56.daylight_hours(self.hass.config.latitude, day_of_year) * 3600

            def covers_daylight(summary) -> bool:
                # A sensor that goes offline at night is fine: it needs readings above zero for most of
                # the daylight (night zeros do not count, so a daytime outage cannot hide behind them).
                return summary is not None and summary.mean is not None and summary.positive_seconds >= max(1800.0, 0.8 * daylight_s)

            if covers_daylight(sol):
                rs = sol.integral / 1e6  # J/m2 -> MJ/m2 (night and short gaps count as dark)
            elif covers_daylight(wu_sol):
                rs, solar_source = wu_sol.integral / 1e6, "wu"
            result = fao56.et0_daily(
                fao56.DayInputs(t_min, t_max, rh_min=rh_min, rh_max=rh_max, rh_mean=rh_mean, wind_2m=wind, rs_mj=rs),
                latitude_deg=self.hass.config.latitude,
                day_of_year=day_of_year,
                elevation_m=float(self.hass.config.elevation or 0),
                default_wind=settings["default_wind"],
                k0=settings["k0"],
                krs=settings["krs"],
                solar_factor=settings["solar_factor"],
            )
            if not math.isfinite(result.et0_mm):
                result = None
            sources = dict(result.sources) if result is not None else {}
            if result is None:
                history = [e for e in state.et0_day_history if isinstance(e, dict) and e.get("date") != entry["date"]]
                state.et0_day_history = [entry, *history][:ET0_HISTORY_DAYS]
                return
            if humidity_source:
                sources["humidity"] = humidity_source
            if wind_source:
                sources["wind"] = wind_source
            if solar_source:
                sources["solar"] = solar_source
            entry.update(
                et0=round(result.et0_mm, 2), sources=sources, t_min=t_min, t_max=t_max,
                rh_min=rh_min, rh_max=rh_max, rh_mean=rh_mean,
                u2=round(result.u2, 2), rs=round(result.rs_mj, 2), ea=round(result.ea_kpa, 3),
            )
        history = [e for e in state.et0_day_history if isinstance(e, dict) and e.get("date") != entry["date"]]
        state.et0_day_history = [entry, *history][:ET0_HISTORY_DAYS]

    @callback
    def _on_midnight(self, now) -> None:
        seed = None
        if self.outdoor_temp_entity:
            seed = _state_temp_c(self.hass.states.get(self.outdoor_temp_entity))
        self._start_new_day(seed_temp=seed)
        self.hass.async_create_task(self.store.async_save())
        self.hass.async_create_task(self._check_deficit_end())

    @callback
    def _on_outdoor_temp_change(self, event: Event) -> None:
        new_state: State | None = event.data.get("new_state")
        if new_state is None:
            return
        temp = _state_temp_c(new_state)
        if temp is None:
            return
        state = self.store.state
        today_iso = dt_util.now().date().isoformat()
        if state.today_date_iso != today_iso:
            # Defensive fallback: the 00:00:00 tick was missed (e.g. HA was
            # down at midnight). Roll the day over now, seeded with this
            # reading, instead of waiting for the next midnight.
            self._start_new_day(seed_temp=temp)
        else:
            # Minimum first, while today_peak_temp_c still shows whether the
            # day had readings before this one: a peak with no minimum only
            # happens on the day this version is first installed (the peak
            # has been tracked since midnight, the minimum hasn't), so that
            # partial day is left as None -- skipped for ET0 -- rather than
            # recorded with a too-narrow temperature range.
            if state.today_min_temp_c is not None:
                state.today_min_temp_c = min(temp, state.today_min_temp_c)
            elif state.today_peak_temp_c is None:
                state.today_min_temp_c = temp
            state.today_peak_temp_c = max(temp, state.today_peak_temp_c) if state.today_peak_temp_c is not None else temp
        self.store.schedule_save()

    @callback
    def _on_daily_shift(self, now) -> None:
        """Port of shift_avocado_daily_peak_temps + shift_avocado_daily_rain
        (both fire at 23:59:50)."""
        state = self.store.state
        # Peak temp shift register
        # A day without a single reading is recorded as "no reading", not
        # as a copy of the day before: a dead sensor's last value then ages
        # out of the 3-day window instead of being carried forward forever.
        # A sensor that is working but hasn't CHANGED today (some templates
        # and slow sensors only report on change; also a day that began
        # while HA was restarting) still has a real reading: its current
        # value. Peak only -- one reading says nothing about the day's range,
        # so the minimum stays None and ET0 skips that day.
        today_peak = state.today_peak_temp_c
        if today_peak is None and self.outdoor_temp_entity:
            current = _state_temp_c(self.hass.states.get(self.outdoor_temp_entity))
            if calc.plausible_temp(current):
                today_peak = current
        state.peak_temp_day_history_c = [
            today_peak,
            state.peak_temp_day_history_c[0],
            state.peak_temp_day_history_c[1],
        ]
        # Daily-minimum shift register, for ET0 -- no fallback on purpose
        # (see state_store.py's min_temp_day_history_c comment).
        state.min_temp_day_history_c = [
            state.today_min_temp_c,
            state.min_temp_day_history_c[0],
            state.min_temp_day_history_c[1],
        ]
        # Rain day shift register (10-deep)
        today_rain = self.today_rain_mm()
        state.rain_day_history_mm = [today_rain, *state.rain_day_history_mm[:9]]
        state.last_shift_date_iso = dt_util.now().date().isoformat()
        self._close_et0_day(dt_util.now().date(), dt_util.utcnow().timestamp())
        self.hass.async_create_task(self.store.async_save())

    def today_rain_mm(self) -> float:
        """Today's rain: the gauge's, or the manual entries' when they say
        more (the higher of the two, never the sum -- see add_manual_rain)."""
        state = self.store.state
        gauge = max(state.rain_tracker().latest_cumulative() - state.rain_midnight_baseline_mm, 0.0)
        source = self._wu()
        estimate = self._sensor_rain()
        if not state.manual_rain_samples and source is None and estimate is None:
            return gauge
        midnight = dt_util.start_of_local_day().timestamp()
        now_ts = dt_util.utcnow().timestamp()
        manual = state.manual_rain_tracker().sum_between_mm(midnight, now_ts)
        wu = source.sum_between(midnight, now_ts) if source is not None else 0.0
        sensor = estimate.sum_between_mm(midnight, now_ts) if estimate is not None else 0.0
        return max(gauge, manual, wu, sensor)

    def avg_peak_temp(self) -> float | None:
        """Average of the real daily peaks recorded in the last 3 days, or
        None when there are none (new zone, or no readings for 3 days)."""
        state = self.store.state
        return calc.three_day_average_peak_temp(state.peak_temp_day_history_c)

    def et0_daily_history(self) -> list[float | None]:
        """Hargreaves ET0 (mm/day) for each of the last three completed
        days, newest first, using Home Assistant's own configured home
        latitude. A day is None when it has no real min+max pair on record
        (a day without readings is recorded as None in both registers)."""
        state = self.store.state
        latitude = self.hass.config.latitude
        today = dt_util.now().date()
        values: list[float | None] = []
        for i, (t_min, t_max) in enumerate(zip(state.min_temp_day_history_c, state.peak_temp_day_history_c)):
            day = today - timedelta(days=i + 1)
            values.append(calc.hargreaves_et0(t_min, t_max, latitude, day.timetuple().tm_yday))
        return values

    def avg_et0(self) -> float | None:
        """3-day average reference ET0 (mm/day), or None until at least
        one full day of min/max tracking has been recorded. Display-only
        for now -- see calculations.py's ET0 section comment."""
        return calc.average_et0(self.et0_daily_history())

    def today_et0_so_far(self) -> float | None:
        """Today's ET0 from the min/max seen SO FAR -- informational only
        (it grows through the day as the temperature range widens)."""
        state = self.store.state
        return calc.hargreaves_et0(
            state.today_min_temp_c,
            state.today_peak_temp_c,
            self.hass.config.latitude,
            dt_util.now().date().timetuple().tm_yday,
        )

    def effective_avg_et0(self) -> float | None:
        """ET0 for the demand model: the real days in the last 3, the same
        way watering_temp treats the temperature. A sensor that drops out
        keeps its last real days until they age out of the window (days
        without readings are recorded as None, never copied forward); with
        none left, None -- the zone then uses its tier target."""
        if not self.outdoor_temp_entity:
            return None
        return self.avg_et0()

    @property
    def demand_model(self) -> str:
        return self.store.state.demand_model

    @property
    def mulch_status(self) -> str:
        return self.store.state.mulch_status

    def mulch_factor(self) -> float:
        """1.0 while mulched (no adjustment); while not mulched, scales the
        routine weekly target by the "Mulch ET Adjustment" number entity
        (-50% to +70%: negative for soil that holds water well, positive for
        fast-drying soil) -- see const.py's MULCH_STATUS_* comment. Folded into `scale`
        alongside growth ramp and deficit mode wherever the routine target
        is computed, so it applies the same way under either demand model."""
        if self.mulch_status != MULCH_STATUS_NOT_MULCHED:
            return 1.0
        return 1.0 + max(self.number("mulch_et_adjustment_pct"), -50.0) / 100.0

    def et_weekly_target_mm(self) -> float | None:
        """The ET demand model's full-strength weekly target (before the
        growth ramp), or None when this zone uses temperature tiers, or
        uses the ET curve but ET0 isn't available right now -- None always
        means "use the tier target", see const.py's DEMAND_MODEL_*."""
        if self.demand_model == DEMAND_MODEL_FAO56:
            daily = self.fao56_daily_demand_mm()
            return daily * 7.0 if daily is not None else None
        if self.demand_model != DEMAND_MODEL_ET:
            return None
        et0 = self.effective_avg_et0()
        if et0 is None:
            return None
        return calc.et_weekly_target_mm(et0, self.kc_for(dt_util.now().date()))  # a 3-day average: today's Kc is close enough

    # ------------------------------------------------------------------
    # The crop factor (Kc): decided in one place
    # ------------------------------------------------------------------
    def _green_up_doy(self) -> int | None:
        """The day of the year a perennial's season starts here; None in the tropics (no dormant season)."""
        climate = self.entry.data.get(CONF_CLIMATE, DEFAULT_CLIMATE)
        doy = KC_GREEN_UP_DOY.get(climate, KC_GREEN_UP_DOY[DEFAULT_CLIMATE])
        if doy is None:
            return None
        if self.hass.config.latitude < 0:
            doy = (doy + SOUTHERN_HEMISPHERE_SHIFT_DAYS - 1) % 365 + 1
        return doy

    def _day_rh_min(self, entry: dict, k0: float) -> float | None:
        """A closed day's minimum humidity for FAO-56 eq. 62: measured, else eq. 63 from the vapour
        pressure the day's ET0 used, else the no-humidity estimate (dew point Tmin - k0)."""
        if entry.get("rh_min") is not None:
            return float(entry["rh_min"])
        t_max, t_min = entry.get("t_max"), entry.get("t_min")
        if t_max is None:
            return None
        es_max = fao56.sat_vapour_pressure(float(t_max))
        if es_max <= 0:
            return None
        if entry.get("ea") is not None:
            return 100.0 * float(entry["ea"]) / es_max
        if t_min is None:
            return None
        return 100.0 * fao56.sat_vapour_pressure(float(t_min) - k0) / es_max

    def kc_climate(self) -> dict[str, Any] | None:
        """The average wind at 2 m and minimum humidity of the last KC_CLIMATE_DAYS completed days that
        have an ET0 record, for FAO-56 eq. 62; None with no such day, or for a zone under a roof.
        {"u2", "rh_min", "days", "rh_source", "wind_source"}."""
        if not self.is_outdoor:
            return None
        k0 = self._fao56_settings()["k0"]
        today = dt_util.now().date()
        wanted = {(today - timedelta(days=i + 1)).isoformat() for i in range(KC_CLIMATE_DAYS)}
        u2s: list[float] = []
        rhs: list[float] = []
        measured = 0
        wind_sources: set[str] = set()
        for e in self.store.state.et0_day_history:
            if not isinstance(e, dict) or e.get("date") not in wanted or e.get("et0") is None:
                continue
            rh = self._day_rh_min(e, k0)
            if e.get("u2") is None or rh is None:
                continue
            u2s.append(float(e["u2"]))
            rhs.append(rh)
            measured += e.get("rh_min") is not None
            wind_sources.add((e.get("sources") or {}).get("wind", "default"))
        if not u2s:
            return None
        return {
            "u2": sum(u2s) / len(u2s),
            "rh_min": sum(rhs) / len(rhs),
            "days": len(u2s),
            "rh_source": "measured" if measured == len(u2s) else ("estimated" if measured == 0 else "mixed"),
            "wind_source": wind_sources.pop() if len(wind_sources) == 1 else "mixed",
        }

    def _kc_base_info(self, day: date, climate: dict[str, Any] | None) -> dict[str, Any]:
        state = self.store.state
        fixed = {
            "kc": self.number("crop_coefficient"), "kc_table": self.number("crop_coefficient"), "source": "fixed",
            "stage": None, "day": None, "crop": None, "climate_adjustment": 0.0, "climate": None,
        }
        crop = self._crop_seasons.get(state.kc_crop) if state.kc_crop else None
        if crop is None:
            return fixed
        strength = self.number("kc_curve_pct") / 100.0
        adjustment = 0.0
        used_climate = None
        if state.kc_climate_adjust and crop.height_m is not None and climate is not None:
            adjustment = fao56.kc_climate_adjustment(climate["u2"], climate["rh_min"], crop.height_m)
            used_climate = climate
        stages = fao56.adjusted_stages(crop.stages, adjustment) if crop.stages is not None else None
        base = {"source": "curve", "crop": crop.crop_id, "climate_adjustment": round(adjustment, 3), "climate": used_climate}
        if crop.season == fao56.SEASON_FLAT or stages is None:
            table = crop.kc_flat
            return {**base, "kc": max(table + adjustment, 0.1) * strength, "kc_table": table, "stage": fao56.STAGE_FLAT, "day": None}
        if crop.season == fao56.SEASON_ANNUAL:
            planted = state.planting_date_ts
            if planted is None:
                return {**fixed, "crop": crop.crop_id}  # Status says: set the planting date
            start = dt_util.as_local(dt_util.utc_from_timestamp(planted)).date()
            d = (day - start).days
            if d < 0:
                return {**fixed, "crop": crop.crop_id}  # planted in the future
            table = fao56.kc_on_day(crop.stages, d)
            return {**base, "kc": fao56.kc_on_day(stages, d) * strength, "kc_table": table, "stage": fao56.kc_stage(stages, d), "day": d}
        green_up = self._green_up_doy()
        if green_up is None:  # tropical: no dormant season
            return {**base, "kc": stages.kc_mid * strength, "kc_table": crop.stages.kc_mid, "stage": fao56.STAGE_FLAT, "day": None}
        d = fao56.perennial_day(day.timetuple().tm_yday, green_up)
        kc, stage = fao56.perennial_kc(stages, d)
        table, _stage = fao56.perennial_kc(crop.stages, d)
        return {**base, "kc": kc * strength, "kc_table": table, "stage": stage, "day": d}

    @property
    def crop_seasons(self) -> dict[str, CropSeason]:
        return self._crop_seasons

    def kc_info(self, day: date, climate: Any = ...) -> dict[str, Any]:
        """This zone's crop factor on `day`, and where it comes from: {"kc", "kc_table", "source",
        "stage", "day", "crop", "climate_adjustment", "climate", "exposure", "exposure_factor",
        "kc_before_exposure"}. source "fixed" = the Crop Factor slider (no curve picked, the crop is
        unknown, or an annual crop with no planting date yet); "curve" = the crop's FAO-56 season.
        The one place Kc is decided. Everything that scales the water, in order: Kc table -> climate
        adjustment (eq. 62) -> Crop Curve Strength -> Sun Exposure -> (weekly target) -> growth ramp x
        deficit mode x mulch (routine_target_scale) -> root-zone limit. Pass `climate` (kc_climate())
        to share one reading over several days."""
        if climate is ...:
            climate = self.kc_climate()
        info = self._kc_base_info(day, climate)
        exposure = self.store.state.sun_exposure if self.is_outdoor else DEFAULT_SUN_EXPOSURE
        factor = SUN_EXPOSURE_FACTORS.get(exposure, 1.0)
        return {**info, "kc_before_exposure": info["kc"], "kc": info["kc"] * factor, "exposure": exposure, "exposure_factor": factor}

    def kc_for(self, day: date, climate: Any = ...) -> float:
        return self.kc_info(day, climate)["kc"]

    def kc_curve_covers_growth(self) -> bool:
        """An annual crop curve counted from a planting date models the young plant itself."""
        crop = self._crop_seasons.get(self.store.state.kc_crop) if self.store.state.kc_crop else None
        if crop is None or crop.season != fao56.SEASON_ANNUAL:
            return False
        return self.kc_info(dt_util.now().date(), None)["source"] == "curve"

    def fao56_et0_entries(self, days: int) -> list[tuple[date, float]]:
        """(date, ET0) of the last `days` completed days that have one, newest first."""
        today = dt_util.now().date()
        wanted = {(today - timedelta(days=i + 1)).isoformat() for i in range(max(days, 0))}
        entries = []
        for e in self.store.state.et0_day_history:
            if isinstance(e, dict) and e.get("date") in wanted and e.get("et0") is not None:
                try:
                    entries.append((date.fromisoformat(e["date"]), float(e["et0"])))
                except (TypeError, ValueError):
                    continue
        return entries

    def fao56_et0_days(self, days: int) -> list[float]:
        """FAO-56 ET0 of the last `days` completed days that have one (newest first)."""
        return [et0 for _day, et0 in self.fao56_et0_entries(days)]

    def _fao56_kc_sum(self, entries: list[tuple[date, float]]) -> float:
        """The sum of each day's ET0 x that day's Kc (Kc changes through a season), with one
        reading of the climate for every day."""
        climate = self.kc_climate()
        return sum(et0 * self.kc_for(d, climate) for d, et0 in entries)

    def fao56_comparison(self) -> tuple[float, float] | None:
        """(this zone's weekly target now, FAO-56's weekly target from the average of the last
        FAO56_OFFER_DAYS days), both as the zone would water them (growth ramp, deficit and
        mulch included), once that many FAO-56 days are on record; else None."""
        values = self.fao56_et0_days(FAO56_OFFER_DAYS)
        if len(values) < FAO56_OFFER_DAYS or not self.outdoor_temp_entity:
            return None
        scale = self.routine_target_scale()
        current = self.et_weekly_target_mm() if self.demand_model == DEMAND_MODEL_ET else None
        if current is None:
            current = self.tier_weekly_target_mm()
        fao = self._fao56_kc_sum(self.fao56_et0_entries(FAO56_OFFER_DAYS)) / len(values) * 7.0
        return current * scale, fao * scale

    def fao56_latest_day(self) -> dict | None:
        """The newest closed day that has an FAO-56 ET0, or None."""
        for entry in self.store.state.et0_day_history:
            if isinstance(entry, dict) and entry.get("et0") is not None:
                return entry
        return None

    def fao56_daily_demand_mm(self) -> float | None:
        """The plant's daily water use by FAO-56: the average ET0 x Kc over the completed days
        since the last real watering (the same window the rain credit looks back over), at
        least one day and at most two weeks. With no FAO-56 day in that window, the last seven
        days; with none at all, None (the zone then uses its tier target, as the ET curve does).
        Today is left out: it isn't over yet, the same as rain."""
        if not self.outdoor_temp_entity or not self.fao56_latest_day():
            return None  # nothing to average (and nothing else is read: no side effects)
        base_ts = dt_util.utcnow().timestamp() - self._rain_pool_elapsed()
        base_day = dt_util.as_local(dt_util.utc_from_timestamp(base_ts)).date()
        days = min(max((dt_util.now().date() - base_day).days, 1), ET0_HISTORY_DAYS)
        entries = self.fao56_et0_entries(days) or self.fao56_et0_entries(7)
        if not entries:
            return None
        return self._fao56_kc_sum(entries) / len(entries)

    def tier_weekly_target_mm(self) -> float:
        """The original temperature-tier weekly target (before the growth
        ramp), from the same inputs the routine cycle uses."""
        return calc.routine_target_weekly_mm(
            self.effective_avg_peak_temp(),
            self.number("hot_temp_threshold"),
            self.number("cool_temp_threshold"),
            self.number("target_weekly_mm"),
            self.number("target_weekly_hot_mm"),
            self.number("target_weekly_cool_mm"),
        )

    # ------------------------------------------------------------------
    # Pause and frost guard
    # ------------------------------------------------------------------
    @property
    def own_paused(self) -> bool:
        """This zone's own Pause switch."""
        return self.store.state.paused

    @property
    def parent_controller(self):
        """The greenhouse this zone is a crop of (its controller), or None."""
        parent_id = self.parent_entry_id
        return self.hass.data.get(DOMAIN, {}).get(parent_id) if parent_id else None

    def paused_by(self) -> str | None:
        """What is pausing this zone: "own" (its Pause switch), "house" (its
        greenhouse's Pause), "area" (its area's Pause), or None."""
        if self.store.state.paused:
            return "own"
        parent = self.parent_controller
        if parent is not None and parent is not self and parent.store.state.paused:
            return "house"
        area = self.area
        if area is not None and area.paused:
            return "area"
        return None

    @property
    def paused(self) -> bool:
        """No watering: the zone's own Pause, its greenhouse's, or its area's."""
        return self.paused_by() is not None

    async def set_paused(self, on: bool, until_ts: float | None = None) -> None:
        """The Pause switch: no deep soak or routine watering -- scheduled
        or "run now" -- until it's switched off (winter, holidays, a
        repair), or until `until_ts` (the Paused Until date). Safety
        watchdogs, service runs and test pulses still work."""
        state = self.store.state
        if on and state.paused:
            # Already paused: a new end date, if one was given (the switch
            # being turned on again keeps the date that's set).
            if until_ts is None or until_ts == state.pause_until_ts:
                return
            state.pause_until_ts = until_ts
            self._schedule_resume()
            await self.store.async_save()
            self._notify_status()
            return
        if state.paused == on:
            return
        now_ts = dt_util.utcnow().timestamp()
        state.paused = on
        state.pause_until_ts = until_ts if on else None
        self._schedule_resume()
        if on:
            state.paused_since_ts = now_ts
            # Stops a cycle that's running or queued for the pump (at once,
            # valve closed and confirmed); a frost wait ends too.
            self._paused_event.set()
            self._cancel_hold_wait()
        else:
            state.paused_since_ts = None
            state.pause_ended_ts = now_ts
            if not self.paused:
                self._paused_event.clear()
        await self.store.async_save()
        self._notify_status()
        for crop in self.crops:
            # A greenhouse's Pause is its crops' Pause too.
            if on:
                await crop.on_area_paused()
            else:
                await crop.on_area_resumed()
            crop._notify_status()
        await self._log_event(
            event_type="Paused" if on else "Resumed",
            status="INFO",
            target_mm=0.0,
            deducted_mm=0.0,
            runtime=0,
        )

    @callback
    def _check_issues(self, _now=None) -> None:
        if not self._stopping:
            issues.async_check(self)

    def number_changed(self, key: str) -> None:
        """A slider was moved (number.py)."""
        if key == "flow_rate_mm_per_min":
            self._check_issues()  # a calibrated flow rate clears its repair at once
        elif key in ("drydown_rain_24h_mm", "drydown_rain_4d_mm", "drydown_rain_7d_mm"):
            self._resync_rain_flags()
        elif key in ("routine_interval_days", "routine_interval_hot_days", "routine_drydown_days"):
            self._notify_status()  # when the next watering is changed with it: show it at once
        elif key in GREENHOUSE_NUMBERS and self.greenhouse.active:
            self.hass.async_create_task(self.greenhouse.async_evaluate("setting"))
        elif key == "rain_sensor_mm_per_hour":
            # Counted so far at the old rate; the rain sensors show while it estimates.
            self._count_sensor_rain(dt_util.utcnow().timestamp())
            self.hass.async_create_task(visibility.async_apply(self.hass, self.entry, self))
        elif key in ROOT_ZONE_KEYS:
            # The interval and the dose follow at once; Root Depth 0 <-> on shows or hides the rest.
            self._notify_status()
            if key == "root_depth_mm":
                self.hass.async_create_task(visibility.async_apply(self.hass, self.entry, self))
        if key in VALVE_OPEN_KEYS:
            self._notify_status()  # the Longest Valve Open Time follows the change at once

    def _schedule_resume(self) -> None:
        """Paused Until: switch Pause off by itself at that time."""
        if self._resume_cancel is not None:
            self._resume_cancel()
            self._resume_cancel = None
        until = self.store.state.pause_until_ts
        if not self.store.state.paused or until is None:
            return

        @callback
        def _resume(now) -> None:
            self._resume_cancel = None
            state = self.store.state
            if self._stopping or not state.paused or state.pause_until_ts is None:
                return
            if state.pause_until_ts > now.timestamp() + 1:
                self._schedule_resume()  # the date moved on meanwhile
                return
            self.hass.async_create_task(self.set_paused(False))

        self._resume_cancel = async_track_point_in_time(
            self.hass, _resume, dt_util.utc_from_timestamp(max(until, dt_util.utcnow().timestamp() + 1))
        )

    def _refuse_if_paused(self) -> None:
        by = self.paused_by()
        if by == "house":  # name the greenhouse that is paused, in the words the Status uses
            raise ServiceValidationError(self._msg("status.paused_house", house=self.parent_entry.title if self.parent_entry else ""))
        if by == "area":
            raise ServiceValidationError(self._msg("status.paused_area", area=self.garden_area or ""))
        if by is not None:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="zone_paused")

    async def run_deep_soak_now(self) -> None:
        """The "Run Deep Soak Now" button and service: the scheduled cycle's
        own code and gates -- but a paused zone says so instead of silently
        doing nothing."""
        self._refuse_without_valve()
        self._refuse_if_paused()
        self._manual_press = True
        try:
            await self.run_deep_soak()
        finally:
            self._manual_press = False

    async def run_routine_now(self) -> None:
        """The "Run Routine Irrigation Now" button and service (see
        run_deep_soak_now). manual=True feeds self-tuning's "early" signal."""
        self._refuse_without_valve()
        self._refuse_if_paused()
        self._manual_press = True
        try:
            await self.run_routine_irrigation(manual=True)
        finally:
            self._manual_press = False

    def frost_guard_c(self) -> float | None:
        """The frost guard's limit in degC, or None when it's off (slider at
        its lowest) or the zone has nothing to read the temperature from (a
        temperature sensor, or else the weather entity's current reading)."""
        if not (self.outdoor_temp_entity or self.weather_entity):
            return None
        limit = self.number("frost_guard_temp")
        if limit <= NUMBER_DEFS["frost_guard_temp"][1]:
            return None
        return limit

    def _frost_temp_c(self) -> float | None:
        """The outdoor temperature for the frost guard, or None when it
        can't be trusted: unreadable, not updated for FROST_TEMP_MAX_AGE
        (a sensor stuck on a cold night reading) or impossible (e.g. a
        probe's -127 error value). None never blocks watering."""
        if self.outdoor_temp_entity:
            state = self.hass.states.get(self.outdoor_temp_entity)
            temp = _state_temp_c(state)
        else:
            # No temperature sensor: the weather entity's current reading.
            state = self.hass.states.get(self.weather_entity) if self.weather_entity else None
            temp = _weather_temp_c(state)
        if state is None or temp is None or temp < FROST_TEMP_MIN_PLAUSIBLE_C:
            return None
        seen = getattr(state, "last_reported", None) or state.last_updated
        if (dt_util.utcnow() - seen).total_seconds() > FROST_TEMP_MAX_AGE_SECONDS:
            return None
        return temp

    def _hold_reason(self) -> tuple[str, dict[str, Any]] | None:
        """The first weather reason that holds a cycle right now, with its numbers, or None. Frost
        (water freezing in the lines or on leaves does more harm than a missed watering), then rain
        and wind (1.8), which never hold a press of Run Now: the person is looking at the garden.
        A reading that can't be trusted never holds anything."""
        limit = self.frost_guard_c()
        temp = self._frost_temp_c() if limit is not None else None
        if temp is not None and limit is not None and temp < limit:
            return "frost", {"temp_c": round(temp, 1), "limit_c": round(limit, 1)}
        if not self._manual_press:
            rain = self._rain_sensor_hold()
            if rain is not None:
                return "rain", rain
            wind = self._wind_hold()
            if wind is not None:
                return "wind", wind
        return None

    def rain_sensor_wet(self) -> bool | None:
        """True while the rain sensor reads wet, False dry, None when there is no sensor or it can't
        be trusted: unavailable, not an on/off state, or wet for a day without a change (stuck)."""
        entity = self.rain_sensor_entity
        state = self.hass.states.get(entity) if entity else None
        if state is None or state.state not in ("on", "off"):
            return None
        wet = (state.state == "on") != self.rain_sensor_inverted
        if wet and self._rain_sensor_wet_seconds(state) > RAIN_SENSOR_STUCK_SECONDS:
            return None
        return wet

    def _rain_sensor_wet_seconds(self, state: State) -> float:
        """How long the sensor has read wet: from the saved start of the spell when there is one (a
        restart resets the entity's last_changed), else from its last change."""
        since = state.last_changed.timestamp()
        start = self.store.state.rain_sensor_wet_start_ts
        if start is not None:
            since = min(since, start)
        return dt_util.utcnow().timestamp() - since

    def _track_rain_sensor_wet(self) -> None:
        """Remember when the current wet spell began (cleared when the sensor reads dry)."""
        entity = self.rain_sensor_entity
        state = self.hass.states.get(entity) if entity else None
        if state is None or state.state not in ("on", "off"):
            return  # unavailable: what was known stands
        if (state.state == "on") != self.rain_sensor_inverted:
            if self.store.state.rain_sensor_wet_start_ts is None:
                self.store.state.rain_sensor_wet_start_ts = state.last_changed.timestamp()
        else:
            self.store.state.rain_sensor_wet_start_ts = None

    def rain_sensor_stuck(self) -> bool:
        """The sensor has read wet for more than a day with no change (a Repairs notice)."""
        entity = self.rain_sensor_entity
        state = self.hass.states.get(entity) if entity else None
        if state is None or state.state not in ("on", "off"):
            return False
        wet = (state.state == "on") != self.rain_sensor_inverted
        return wet and self._rain_sensor_wet_seconds(state) > RAIN_SENSOR_STUCK_SECONDS

    def _rain_sensor_hold(self) -> dict[str, Any] | None:
        """The rain sensor reads wet: the cycle waits for it to dry (an unreadable sensor never holds)."""
        if not self.rain_sensor_wet():
            return None
        state = self.hass.states.get(self.rain_sensor_entity)
        return {"sensor": (state.name if state is not None else None) or self.rain_sensor_entity}

    def _wind_now_kmh(self) -> float | None:
        """The wind in km/h now: the wind sensor, else the weather entity's current wind. None when
        there is none, or it is older than WIND_MAX_AGE_SECONDS (a stuck reading never holds)."""
        if self.wind_entity:
            state, key = self.hass.states.get(self.wind_entity), "wind"
        elif self.weather_entity:
            state, key = self.hass.states.get(self.weather_entity), "weather_wind"
        else:
            return None
        speed = self._et0_reading(key, state)
        if speed is None:
            return None
        seen = getattr(state, "last_reported", None) or state.last_updated
        if (dt_util.utcnow() - seen).total_seconds() > WIND_MAX_AGE_SECONDS:
            return None
        return speed * 3.6

    def _wind_hold(self) -> dict[str, Any] | None:
        """A sprinkler zone waits while the wind is above its limit: the spray would drift and the
        water not land where it is meant to. Drip and soaker lines don't care; 0 is off."""
        if self.irrigation_method not in WIND_HOLD_SEED_KMH or not self.is_outdoor:
            return None
        limit = self.number("wind_hold_kmh")
        if limit <= 0:
            return None
        wind = self._wind_now_kmh()
        if wind is None or wind <= limit:
            return None
        return {"wind_kmh": round(wind, 1), "limit_kmh": round(limit, 1)}

    def _hold_phone_params(self, reason: str, numbers: dict[str, Any]) -> dict[str, Any]:
        if reason == "frost":
            return {"temp": units.temp_text(numbers["temp_c"], self.imperial), "limit": units.temp_text(numbers["limit_c"], self.imperial)}
        if reason == "wind":
            return {"wind": units.speed_text(numbers["wind_kmh"], self.imperial), "limit": units.speed_text(numbers["limit_kmh"], self.imperial)}
        return {"sensor": numbers.get("sensor", "")}

    async def _weather_blocks(self, cycle: str) -> bool:
        """A due cycle waits while the weather is against it (_hold_reason): frost, a rain sensor that
        reads wet, or wind on a sprinkler zone. Cycles usually run early in the morning, so the zone
        checks again every hour, up to HOLD_RETRY_COUNT times, before leaving it to the next scheduled
        time. While the deep soak waits, the routine waits for it too (a finished deep soak counts as
        the routine watering)."""
        hold = self._hold_reason()
        if hold is None:
            self._hold_held.discard(cycle)
            if cycle == "routine" and "deep_soak" in self._hold_held:
                self._hold_held.add(cycle)
                await self._decide(cycle, "waiting_deep_soak")
                return True
            if not self._hold_held:
                self._cancel_hold_wait()
            return False

        reason, numbers = hold
        if not self._hold_held and self._hold_retry_cancel is None and not self._hold_rechecking:
            # A new hold (not a re-check of the current one).
            self._hold_rechecks = 0
            self._hold_notified = set()
        self._hold_held.add(cycle)
        if self._hold_retry_cancel is None and not self._hold_rechecking and self._hold_rechecks < HOLD_RETRY_COUNT:
            self._schedule_hold_recheck()
        waiting = self._hold_retry_cancel is not None or (
            self._hold_rechecking and self._hold_rechecks < HOLD_RETRY_COUNT
        )
        if not waiting:
            self._hold_held.discard(cycle)
        await self._decide(
            cycle,
            f"waiting_{reason}" if waiting else f"skipped_{reason}",
            **numbers,
            hours=HOLD_RETRY_COUNT,
            rechecks=self._hold_rechecks,  # so a restart doesn't start the count over
        )
        # One phone message per cycle and reason, not one per re-check (a hold that changes reason,
        # frost cleared and now raining, tells the new one).
        first = (cycle, reason) not in self._hold_notified
        self._hold_notified.add((cycle, reason))
        kind = "Deep Soak" if cycle == "deep_soak" else "Routine Irrigation"
        await self._log_event(
            event_type=f"{kind} Skipped ({reason.title()})",
            status="Skipped",
            target_mm=0.0,
            deducted_mm=0.0,
            runtime=0,
            notify_phone=first,
            message="frost" if reason == "frost" else "rain" if reason == "rain" else "wind",  # (literal keys: checked by a test)
            params={"cycle": self._cycle_name(kind), "hours": HOLD_RETRY_COUNT, **self._hold_phone_params(reason, numbers)},
            extra_log=(
                {
                    "frost": f"Outdoor temperature {numbers.get('temp_c')} C is below the frost guard ({numbers.get('limit_c')} C); ",
                    "rain": f"The rain sensor {numbers.get('sensor')} reads wet; ",
                    "wind": f"Wind {numbers.get('wind_kmh')} km/h is above the wind hold ({numbers.get('limit_kmh')} km/h); ",
                }[reason]
                + (
                    "no re-checks left."
                    if not waiting
                    else f"re-check {self._hold_rechecks} of {HOLD_RETRY_COUNT}."
                    if self._hold_rechecking
                    else "checking again in an hour."
                )
            ),
        )
        return True

    def _schedule_hold_recheck(self) -> None:
        @callback
        def _due(_now) -> None:
            self._hold_retry_cancel = None
            if self._stopping:
                return
            self._hold_rechecks += 1
            self.hass.async_create_task(self._hold_recheck())

        self._hold_retry_cancel = async_call_later(self.hass, HOLD_RETRY_SECONDS, _due)

    async def _hold_recheck(self) -> None:
        """One hourly frost re-check: the waiting cycles, deep soak first,
        through all their usual gates."""
        cycles = [c for c in ("deep_soak", "routine") if c in self._hold_held]
        self._hold_held.clear()
        self._hold_rechecking = True
        try:
            for cycle in cycles:
                await (self.run_deep_soak() if cycle == "deep_soak" else self.run_routine_irrigation())
        finally:
            self._hold_rechecking = False
        if self._hold_held and not self._stopping and self._hold_rechecks < HOLD_RETRY_COUNT:
            self._schedule_hold_recheck()
        else:
            self._hold_held.clear()
        self._notify_status()

    def _resume_hold_wait(self) -> None:
        """After a restart or reload: a frost wait from earlier today picks
        up again (without a second phone message)."""
        latest = self._today_decision()
        decisions = self.store.state.decisions if isinstance(self.store.state.decisions, dict) else {}
        held = {
            cycle
            for cycle, decision in decisions.items()
            if cycle in ("routine", "deep_soak")
            and isinstance(decision, dict)
            and decision.get("code") in WAITING_HOLD_CODES
            and latest is not None
            and isinstance(decision.get("ts"), (int, float))
            and dt_util.as_local(dt_util.utc_from_timestamp(decision["ts"])).date() == dt_util.now().date()
        }
        rechecks = max(
            (
                decisions[cycle].get("params", {}).get("rechecks", 0)
                if isinstance(decisions[cycle].get("params"), dict)
                else 0
                for cycle in held
            ),
            default=0,
        )
        if not held or self.paused or not isinstance(rechecks, int) or rechecks >= HOLD_RETRY_COUNT:
            return
        self._hold_rechecks = rechecks
        self._hold_held = held
        # Told already before the restart: no second phone message for the same reason.
        self._hold_notified = {
            (cycle, decisions[cycle]["code"][len("waiting_"):]) for cycle in held
            if decisions[cycle]["code"] != "waiting_deep_soak"
        }
        self._schedule_hold_recheck()

    def _cancel_hold_wait(self) -> None:
        if self._hold_retry_cancel is not None:
            self._hold_retry_cancel()
            self._hold_retry_cancel = None
        self._hold_held.clear()

    def watering_temp(self) -> tuple[float | None, str]:
        """The temperature that picks the hot/cool/normal tier, and where it
        came from:

        - "sensor": the average of the real daily peaks of the last 3 days.
        - "last_known": the same, while the sensor is currently offline --
          its last real days still count until they age out of the window
          (a day with no reading at all is recorded as none, never copied
          forward, so a dead sensor can't hold a tier for more than 3 days).
        - "fallback": a sensor is configured but no real day is on record
          (a new zone before its first full day, or offline 3+ days): the
          Fallback / Manual Temperature slider.
        - "manual": no sensor on this zone: the same slider, which is then
          how you tell the zone about a hot or cool spell by hand.

        The temperature is None only while the slider has no value (see
        _seed_fallback_temp) -- the tier functions read that as normal."""
        fallback = self.fallback_temp()
        entity_id = self.outdoor_temp_entity
        if not entity_id:
            return fallback, "manual"
        avg = self.avg_peak_temp()
        if avg is None:
            return fallback, "fallback"
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unavailable", "unknown"):
            return avg, "last_known"
        return avg, "sensor"

    def effective_avg_peak_temp(self) -> float | None:
        """The temperature every watering decision uses -- see
        watering_temp. avg_peak_temp() above is the plain recorded average
        (None without real data), shown on the diagnostic sensor."""
        return self.watering_temp()[0]

    def growth_ramp_fraction(self) -> float:
        """See const.py's GROWTH_RAMP_CURVES comment. Returns 1.0 (no
        adjustment) whenever the feature is off, or on but no planting date
        has been set yet -- an enabled-but-unconfigured ramp must never
        silently reduce watering.

        A manual override (select.py's growth-stage select, paired with the
        "growth_stage_override_pct" slider) takes precedence over the
        planting-date curve whenever it's active -- but, like the curve
        itself, ONLY while the zone's growth-ramp profile isn't "off": off
        must always mean "no adjustment, ever," regardless of what the
        override happens to be set to, or a person could accidentally scale
        down a mature-tree zone's watering just by touching the wrong
        dashboard slider."""
        profile = self.growth_ramp_profile
        if profile == GROWTH_RAMP_OFF:
            return 1.0
        if self.store.state.growth_stage_mode != GROWTH_STAGE_MODE_AUTO:
            return max(0.0, min(1.0, self.number("growth_stage_override_pct") / 100.0))
        if self.kc_curve_covers_growth():
            return 1.0  # the crop's own season curve already models the young plant
        planting_ts = self.store.state.planting_date_ts
        if planting_ts is None:
            return 1.0
        curve = self._custom_growth_ramp_curve() if profile == GROWTH_RAMP_CUSTOM else GROWTH_RAMP_CURVES.get(profile)
        if not curve:
            return 1.0
        days_since_planting = max((dt_util.utcnow().timestamp() - planting_ts) / 86400.0, 0.0)
        return calc.growth_ramp_fraction(days_since_planting, curve)

    def _custom_growth_ramp_curve(self) -> list[tuple[float, float]]:
        """Builds a curve from the "growth_ramp_custom_*" sliders (const.py),
        for a person's own plant-specific ramp instead of the three fixed
        presets -- e.g. a chili pepper and a young avocado tree can each get
        their own real numbers instead of both settling for whichever preset
        curve happens to fit best. Percent sliders are clamped to [0, 100]
        and the points are sorted by day before use, so entering the two
        midpoints (or the "day reaching 100%" point) out of order reorders
        the curve rather than producing a broken/backwards ramp -- and two
        points landing on the same day is handled the same way the fixed
        curves already handle it (calculations.growth_ramp_fraction treats
        equal-day points as a vertical step, not a divide-by-zero)."""
        def pct(key: str) -> float:
            return max(0.0, min(100.0, self.number(key))) / 100.0

        points = [
            (0.0, pct("growth_ramp_custom_start_pct")),
            (max(self.number("growth_ramp_custom_point1_day"), 0.0), pct("growth_ramp_custom_point1_pct")),
            (max(self.number("growth_ramp_custom_point2_day"), 0.0), pct("growth_ramp_custom_point2_pct")),
            (max(self.number("growth_ramp_custom_full_day"), 0.0), 1.0),
        ]
        return sorted(points, key=lambda p: p[0])

    def rain_windows(self) -> dict[str, float]:
        """Rain per rolling window: the gauge's, or the manual entries' when
        they say more. The short "raining now" windows are the gauge's
        alone -- manual rain is entered after the fact."""
        now_ts = dt_util.utcnow().timestamp()
        state = self.store.state
        windows = state.rain_tracker().all_windows_mm(now_ts)
        if state.manual_rain_samples:
            manual = state.manual_rain_tracker().all_windows_mm(now_ts)
            for name, value in manual.items():
                if name not in SHORT_RAIN_WINDOWS:
                    windows[name] = max(windows[name], value)
        estimate = self._sensor_rain()
        if estimate is not None:
            # Counted as it falls: the "raining now" windows too.
            for name, value in estimate.all_windows_mm(now_ts).items():
                windows[name] = max(windows[name], value)
        source = self._wu()
        if source is not None:
            # Weather Underground: only rain that arrived fresh counts as
            # "raining now" (see wu_logic.FRESH_GAP_SECONDS).
            for name, minutes in RAIN_WINDOWS_MINUTES.items():
                start = now_ts - minutes * 60
                value = source.fresh_sum_since(start) if name in SHORT_RAIN_WINDOWS else source.sum_between(start, now_ts)
                windows[name] = max(windows[name], value)
        return windows

    def rain_since(self, since_ts: float) -> float:
        """Actual measured rain (mm) between `since_ts` and now -- used by
        the forecast dry-override to check "has it actually rained", as
        opposed to the fixed rolling windows in rain_windows()."""
        now_ts = dt_util.utcnow().timestamp()
        window_minutes = max(now_ts - since_ts, 0.0) / 60.0
        state = self.store.state
        gauge = state.rain_tracker().window_sum_mm(window_minutes, now_ts)
        source = self._wu()
        wu = source.sum_between(since_ts, now_ts) if source is not None else 0.0
        estimate = self._sensor_rain()
        if estimate is not None:
            wu = max(wu, estimate.sum_between_mm(since_ts, now_ts))
        if not state.manual_rain_samples:
            return max(gauge, wu)
        return max(gauge, wu, state.manual_rain_tracker().window_sum_mm(window_minutes, now_ts))

    # ------------------------------------------------------------------
    # Lock / abort helpers
    # ------------------------------------------------------------------
    async def _set_lock(self, on: bool) -> None:
        if on and self._stopping:
            return  # nothing new starts once this zone is stopping
        state = self.store.state
        state.lock_on = on
        state.lock_set_ts = dt_util.utcnow().timestamp() if on else None
        state.lock_valve = self.valve_entity if on else None
        # Which run took the lock, so a cancelled run frees only its own.
        self._lock_owner = asyncio.current_task() if on else None
        await self.store.async_save()
        self._notify_status()
        if self._lock_stale_cancel:
            self._lock_stale_cancel()
            self._lock_stale_cancel = None
        if on:
            self._schedule_stale_lock_watchdog(state.lock_set_ts)

    async def _set_abort(self, on: bool) -> None:
        self.store.state.abort_on = on
        await self.store.async_save()
        if on:
            self._abort_event.set()
        else:
            self._abort_event.clear()

    def _schedule_stale_lock_watchdog(self, lock_set_ts: float) -> None:
        fire_at = dt_util.utc_from_timestamp(lock_set_ts + STALE_LOCK_MINUTES * 60)
        self._lock_stale_cancel = async_track_point_in_time(self.hass, self._on_stale_lock, fire_at)

    @callback
    def _on_stale_lock(self, now) -> None:
        """Port of avocado_mutex_safety_watchdog (lock stuck ON 180min)."""
        if not self.store.state.lock_on:
            return
        if self._runs or self._service_active:
            # A watering that is still running (many pulses with long soaks, or a Water now in
            # pulses, can take longer than this) is not a stuck lock: check again later. A valve
            # that stays open is the stuck-valve watchdog's job.
            self._lock_stale_cancel = async_track_point_in_time(
                self.hass, self._on_stale_lock, dt_util.utcnow() + timedelta(minutes=30)
            )
            return
        self.hass.async_create_task(self._fire_stale_lock())

    async def _fire_stale_lock(self) -> None:
        await self._set_lock(False)
        await self._log_event(
            event_type="Stale Lock Watchdog Fired",
            status="CRITICAL",
            target_mm=0.0,
            deducted_mm=0.0,
            runtime=0,
            notify_phone=True,
            message="stale_lock",
            level=LEVEL_WARNING,
        )

    # ------------------------------------------------------------------
    # Valve watchdogs: stuck-on (150min), power-loss mid-cycle (10min),
    # power-restore anomaly
    # ------------------------------------------------------------------
    @callback
    def _on_valve_state_change(self, event: Event) -> None:
        old_state: State | None = event.data.get("old_state")
        new_state: State | None = event.data.get("new_state")
        if new_state is None:
            return
        if event.data.get("entity_id") != zone_valve.state_entity(self.hass, self.valve_entity):
            return  # an OpenSprinkler station's enable switch: not the valve's open / closed state

        if (master := self._master()) is not None:
            master.valve_changed(self, zone_valve.is_open(new_state))
        if zone_valve.is_open(new_state) and zone_valve.is_open(old_state):
            # Open -> closing (or an attribute change) while the clock runs, or after it already
            # fired: keep it. Re-arming would put the deadline in the past and fire it again.
            if self._valve_stuck_cancel is not None or self._valve_stuck_fired:
                return
        if self._valve_stuck_cancel:
            self._valve_stuck_cancel()
            self._valve_stuck_cancel = None
        if self._power_loss_cancel:
            self._power_loss_cancel()
            self._power_loss_cancel = None

        # Anchor to the state's own last_changed timestamp rather than
        # dt_util.utcnow() taken here -- this callback can run a moment
        # after the state actually changed (event-loop scheduling, or a
        # slow test/CI run), and anchoring to "now" at execution time lets
        # that gap silently steal minutes from the watchdog window.
        if zone_valve.is_open(new_state):
            # A valve entity reports opening, then open: time it from when it first began to open.
            # open -> closing -> open must not restart the clock: count from the first opening.
            if not zone_valve.is_open(old_state) or self._valve_open_since is None:
                self._valve_open_since = new_state.last_changed
            self._arm_valve_stuck_watchdog(self._valve_open_since)
        else:
            self._valve_open_since = None
            self._valve_stuck_fired = False
            self._valve_stuck_retries = 0
        if not zone_valve.is_open(new_state) and new_state.state == "unavailable":
            fire_at = new_state.last_changed + timedelta(minutes=POWER_LOSS_GRACE_MINUTES)
            self._power_loss_cancel = async_track_point_in_time(self.hass, self._on_power_loss, fire_at)

        if old_state is not None and old_state.state == "unavailable" and new_state.state != "unavailable":
            self.hass.async_create_task(self._on_power_restore(new_state))

    def _valve_stuck_limit_minutes(self) -> float:
        expected = self._expected_pulse_minutes
        if expected is None:
            return VALVE_STUCK_ON_MINUTES
        return max(VALVE_STUCK_ON_MINUTES, expected + VALVE_STUCK_MARGIN_MINUTES)

    @callback
    def _arm_valve_stuck_watchdog(self, turned_on_at) -> None:
        if self._valve_stuck_cancel:
            self._valve_stuck_cancel()
        self._valve_stuck_limit_armed = self._valve_stuck_limit_minutes()
        fire_at = turned_on_at + timedelta(minutes=self._valve_stuck_limit_armed)
        self._valve_stuck_cancel = async_track_point_in_time(self.hass, self._on_valve_stuck, fire_at)

    @callback
    def _on_valve_stuck(self, now) -> None:
        """Port of avocado_valve_safety_watchdog (150min stuck ON)."""
        self._valve_stuck_cancel = None
        self._valve_stuck_fired = True
        self.hass.async_create_task(self._fire_valve_stuck())

    async def _fire_valve_stuck(self) -> None:
        limit = getattr(self, "_valve_stuck_limit_armed", VALVE_STUCK_ON_MINUTES)
        await self._set_abort(True)
        await self._set_lock(False)
        # The zone valve and the backup valve are closed together, each with a time limit: one device
        # that never answers must not hold the other, or the alert (1.8.3).
        master = self._master()
        await asyncio.gather(
            zone_valve.async_close_bounded(self.hass, self.valve_entity),
            master.async_emergency_close(self, master_valve.REASON_VALVE_STUCK, stop_caller=False)
            if master is not None
            else asyncio.sleep(0),
            return_exceptions=True,
        )
        closed = await self._valve_confirmed_closed(self.valve_entity)
        if not closed and self._valve_stuck_retries < VALVE_STUCK_MAX_RETRIES:
            # Still open: tell it again in a few minutes rather than leaving it to a person.
            self._valve_stuck_retries += 1
            if self._valve_stuck_cancel:
                self._valve_stuck_cancel()
            self._valve_stuck_cancel = async_track_point_in_time(
                self.hass, self._on_valve_stuck, dt_util.utcnow() + timedelta(minutes=VALVE_STUCK_RETRY_MINUTES)
            )
        await self._log_event(
            event_type="Valve Stuck Watchdog Fired" if closed else "Valve Stuck Watchdog: Still Open",
            status="CRITICAL",
            target_mm=0.0,
            deducted_mm=0.0,
            runtime=int(limit),
            notify_phone=True,
            message="valve_watchdog" if closed else "valve_watchdog_still_open",
            params={"minutes": f"{limit:.0f}"},
            level=LEVEL_WARNING,
            always_notify=True,  # water may have run unattended: even with Notifications off
        )

    @callback
    def _on_power_loss(self, now) -> None:
        """Port of avocado_power_loss_abort (unavailable 10min mid-cycle)."""
        if not self.store.state.lock_on:
            return
        self.hass.async_create_task(self._fire_power_loss())

    async def _fire_power_loss(self) -> None:
        await self._set_abort(True)
        await self._set_lock(False)
        await self._log_event(
            event_type="Power Loss Mid-Cycle",
            status="ABORTED",
            target_mm=0.0,
            deducted_mm=0.0,
            runtime=0,
            notify_phone=True,
            message="power_loss",
            level=LEVEL_WARNING,
        )

    async def _on_power_restore(self, new_state: State) -> None:
        """Port of avocado_power_restore_check."""
        if (self._runs or self._service_active) and self._pulse_started_ts is not None:
            # A pulse of this zone's own run is open right now: the valve was offline for a moment
            # and is still watering, not a leftover. The run (and the stuck-valve watchdog) stay in
            # charge of closing it (1.8.3).
            _LOGGER.info("ZoneFlow: valve back online during a pulse (%s), left to the run", new_state.state)
        elif zone_valve.is_open(new_state):
            await zone_valve.async_close_bounded(self.hass, self.valve_entity)
            await self._log_event(
                event_type="Power Restore Anomaly",
                status="CRITICAL",
                target_mm=0.0,
                deducted_mm=0.0,
                runtime=0,
                notify_phone=True,
                message="power_restore_anomaly",
                level=LEVEL_WARNING,
                always_notify=True,  # a valve found open: even with Notifications off
            )
        else:
            _LOGGER.info("ZoneFlow: valve back online, confirmed %s (safe)", new_state.state)

    async def _on_startup(self, event) -> None:
        """Merged port of avocado_stale_lock_on_startup + avocado_startup_lock_reset."""
        await asyncio.sleep(STARTUP_GRACE_SECONDS)
        state = self.store.state
        if (master := self._master()) is not None:
            # A run cut off by the restart may have left it open, with or without a stale lock (nothing
            # holds it yet: a run that already has it is left alone).
            await master.async_close_if_idle()
        if not state.lock_on:
            return
        # A lock taken after startup belongs to a cycle running right now
        # (e.g. a scheduled run that began during the grace period) -- not
        # stale. Clearing it would close that valve mid-pulse and let a
        # second cycle start while the first is still running.
        if state.lock_set_ts is not None and state.lock_set_ts >= self._setup_ts:
            return
        lock_valve = state.lock_valve
        await self._set_lock(False)
        await self._set_abort(False)
        # The valve the lock was taken for, which a changed valve setting
        # may no longer name, and the zone's current valve.
        for valve in dict.fromkeys(v for v in (lock_valve, self.valve_entity) if v):
            valve_state = zone_valve.get_state(self.hass, valve)
            if valve_state is not None and valve_state.state not in ("unavailable", *zone_valve.CLOSED_STATES):
                await zone_valve.async_close(self.hass, valve)
        await self._log_event(
            event_type="Stale Lock Cleared On Startup",
            status="ABORTED",
            target_mm=0.0,
            deducted_mm=0.0,
            runtime=0,
            notify_phone=True,
            message="restart_lock_cleared",
            level=LEVEL_WARNING,
        )

    # ------------------------------------------------------------------
    # Irrigation cycles
    # ------------------------------------------------------------------
    async def _pump_watts(self) -> float:
        entity_id = self.pump_power_entity
        if not entity_id:
            return 0.0
        state = self.hass.states.get(entity_id)
        try:
            return float(state.state) if state else 0.0
        except (TypeError, ValueError):
            return 0.0

    def flow_meter_now(self) -> tuple[str, float] | None:
        """(kind, value) of the flow meter now: litres for a running total, L/min for a rate. None
        with no meter, a reading that can't be parsed, or a unit that is neither (1.8: a rate was
        read as a total before)."""
        entity_id = self.flow_meter_entity
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None:
            return None
        try:
            value = float(state.state)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(value):
            return None
        unit = state.attributes.get("unit_of_measurement")
        kind = flow_meter.meter_kind(unit)
        if kind == flow_meter.METER_TOTAL:
            return kind, self.meter_litres(value, unit)
        if kind == flow_meter.METER_RATE:
            return kind, flow_meter.to_l_min(value, unit)
        return None

    def flow_meter_kind(self) -> str | None:
        """What the flow meter reports (flow_meter.METER_*), from its unit; None when it can't be told."""
        state = self.hass.states.get(self.flow_meter_entity) if self.flow_meter_entity else None
        return flow_meter.meter_kind(state.attributes.get("unit_of_measurement")) if state is not None else None

    async def _flow_meter_reading(self) -> float | None:
        """The flow meter's running total in litres, or None (no meter, no usable reading, or a meter
        that reports a rate: its litres come from the run's tracker). None (not 0.0) so a caller can
        tell "no data" apart from "reads zero"."""
        reading = self.flow_meter_now()
        return reading[1] if reading is not None and reading[0] == flow_meter.METER_TOTAL else None

    def zone_area_m2(self) -> float | None:
        """The area the zone waters (1.8): the Zone Area setting, else worked out from Zone Flow and the
        Flow Rate (L/min / mm/min = m²). None when neither is known."""
        area = self.number("zone_area_m2")
        if area > 0:
            return area
        flow, rate = self.number("zone_flow_l_min"), self.number("flow_rate_mm_per_min")
        return flow / rate if flow > 0 and rate > 0 else None

    def flow_delivery_problem(self) -> str | None:
        """Why this zone can't stop its pulses on the flow meter right now (None: it can). The run then
        waters on time, as before."""
        if self.store.state.delivery_mode != DELIVERY_FLOW:
            return "off"
        if not self.flow_meter_entity:
            return "no_meter"
        state = self.hass.states.get(self.flow_meter_entity)
        if state is None or zone_valve.is_offline(state):
            return "meter_offline"
        if self.flow_meter_kind() is None:
            return "unknown_unit"
        if self.zone_area_m2() is None:
            return "no_area"
        for other in self.hass.data.get(DOMAIN, {}).values():
            if (
                isinstance(other, ZoneFlowController) and other is not self
                and other.flow_meter_entity == self.flow_meter_entity
                and other._pump_lock_key != self._pump_lock_key
            ):
                return "shared_meter"  # another zone could water at the same time and count here
        return None

    def _expected_l_min(self) -> float | None:
        """How much the zone normally takes, L/min: Zone Flow, else the (learned) flow rate x area."""
        if self.number("zone_flow_l_min") > 0:
            return self.number("zone_flow_l_min")
        area = self.zone_area_m2()
        rate = self.store.state.flow_learned_mm_per_min or self.number("flow_rate_mm_per_min")
        return rate * area if area and rate > 0 else None

    def _start_flow_tracker(self) -> Any:
        """Count litres while the valve is open (any run, either mode). Returns the unsubscriber."""
        self._flow = None
        reading = self.flow_meter_now()
        if reading is None:
            return None
        kind, value = reading
        self._flow = flow_meter.FlowTracker(kind, value, dt_util.utcnow().timestamp())
        entity = self.flow_meter_entity
        unsubs = [async_track_state_change_event(self.hass, [entity], self._on_flow_reading)]
        if EVENT_STATE_REPORTED is not None:
            # A steady rate (10 L/min again) is no state change, only a "state reported".
            unsubs.append(self.hass.bus.async_listen(
                EVENT_STATE_REPORTED, self._on_flow_reading, event_filter=callback(lambda data: data.get("entity_id") == entity)
            ))

        def unsub() -> None:
            for remove in unsubs:
                remove()

        return unsub

    @callback
    def _on_flow_reading(self, _event: Event) -> None:
        tracker = self._flow
        reading = self.flow_meter_now()
        if tracker is None or reading is None or reading[0] != tracker.kind:
            return  # unavailable, unparsable or a changed unit: skipped
        tracker.update(reading[1], dt_util.utcnow().timestamp())
        self._flow_tick.set()

    def _runaway_flow(self, now: float, opened: float) -> bool:
        """Far more water than the zone takes, for a minute (not while empty pipes fill)."""
        expected = self._expected_l_min()
        rate = self._flow.rate_l_min(now) if self._flow is not None else None
        if not expected or rate is None or now - opened < FLOW_HIGH_SECONDS or rate <= FLOW_HIGH_FACTOR * expected:
            self._high_flow_since = None
            return False
        if self._high_flow_since is None:
            self._high_flow_since = now
        return now - self._high_flow_since >= FLOW_HIGH_SECONDS

    async def _wait_pulse_volume(self, pulse_target_l: float, limit_seconds: float) -> str:
        """The open-valve wait when watering by the meter. Ends with "volume" (delivered), "limit" (the
        time limit), "meter_silent" (nothing counted for FLOW_START_GRACE_SECONDS), "high_flow", or
        "stopped" (an abort, reload or pause: the code after the wait deals with it)."""
        loop = asyncio.get_running_loop()
        tracker = self._flow
        opened = dt_util.utcnow().timestamp()
        start_l = tracker.litres(opened)
        deadline = loop.time() + limit_seconds
        lag = min(self.store.state.flow_close_lag_l, 0.25 * pulse_target_l)
        self._high_flow_since = None
        waker = asyncio.ensure_future(self._abort_or_service_stop(False))
        try:
            while True:
                now = dt_util.utcnow().timestamp()
                if tracker.litres(now) - start_l >= pulse_target_l - lag:
                    return "volume"
                if min(tracker.flowing_since(now), now - opened) > FLOW_START_GRACE_SECONDS:
                    return "meter_silent"
                if self._runaway_flow(now, opened):
                    return "high_flow"
                left = deadline - loop.time()
                if left <= 0:
                    return "limit"
                self._flow_tick.clear()
                tick = asyncio.ensure_future(self._flow_tick.wait())
                done, _ = await asyncio.wait(
                    {waker, tick}, timeout=min(left, FLOW_POLL_SECONDS), return_when=asyncio.FIRST_COMPLETED
                )
                tick.cancel()
                if waker in done:
                    return "stopped"
        finally:
            waker.cancel()

    async def _stop_for_high_flow(self, kind: str, valve: str) -> None:
        """A burst or loose pipe: close the valve now (and the master behind it), alert even with
        Notifications off. The run ends interrupted; the lock goes only once the valve is closed."""
        self._expected_pulse_minutes = None
        self._high_flow_closed = await self._close_cycle_valve()
        if self._master() is None:
            # No master valve to latch: the zone itself stays closed until Reset Lock (1.8.3).
            self.store.state.high_flow_latch = True
            await self.store.async_save()
        now = dt_util.utcnow().timestamp()
        rate = self._flow.rate_l_min(now) if self._flow is not None else None
        if (master := self._master()) is not None:
            await master.async_emergency_close(self, master_valve.REASON_HIGH_FLOW, stop_caller=False)
        await self._log_event(
            event_type="Flow Too High",
            status="CRITICAL",
            target_mm=0.0,
            deducted_mm=0.0,
            runtime=0,
            notify_phone=True,
            message="flow_too_high",
            params={
                "cycle": self._cycle_name(kind), "valve": valve,
                "rate": units.volume_text(rate or 0.0, self.imperial),
                "expected": units.volume_text(self._expected_l_min() or 0.0, self.imperial),
            },
            level=LEVEL_WARNING,
            always_notify=True,
        )

    def _flow_pulse_limit_minutes(self, kind: str, pulse_minutes: float, count: int) -> float:
        """The longest a pulse may run when watering by the meter: the planned time plus the allowance,
        but never past the run's runtime cap shared over its pulses (and never shorter than planned)."""
        allowance = 1 + self.number("flow_time_allowance_pct") / 100
        cap = self.number("deep_soak_max_runtime_minutes" if kind == "Deep Soak" else "max_runtime_minutes")
        return max(pulse_minutes, min(pulse_minutes * allowance, cap / max(count, 1)))

    def _flow_target_for(self, mm: float) -> float | None:
        """The litres a watering of `mm` stops at when the zone waters by its meter, else None."""
        if mm <= 0 or self.flow_delivery_problem() is not None:
            return None
        return mm * self.zone_area_m2()

    def _given_amount(self, planned_minutes: float) -> tuple[float, float]:
        """(minutes, mm) a completed watering gave: what the meter counted in flow mode, else the plan."""
        area = self.zone_area_m2()
        if self._flow_used and self._run_liters is not None and area:
            return self._delivered_minutes, self._run_liters / area
        return planned_minutes, planned_minutes * self.number("flow_rate_mm_per_min")

    def _learn_flow_rate(self) -> None:
        """A completed flow-mode run measured the zone's real flow rate: averaged into the learned one.
        Never written to the Flow Rate setting (Check my setup points out a big difference)."""
        area = self.zone_area_m2()
        minutes = self._open_seconds / 60.0
        if not (self._flow_used and self._run_liters and area and minutes >= FLOW_LEARN_MIN_MINUTES):
            return
        measured = self._run_liters / area / minutes
        state = self.store.state
        old = state.flow_learned_mm_per_min
        state.flow_learned_mm_per_min = measured if old is None else old + FLOW_LEARN_WEIGHT * (measured - old)
        state.flow_learned_runs += 1

    async def _report_flow_delivery(self, kind: str, tracker: flow_meter.FlowTracker, completed: bool) -> None:
        """After a run that watered by the meter: a meter that stopped counting (the run finished on
        time), or a run that hit its time limit well short of its litres (a blocked filter, low
        pressure). Each one warning, not one per pulse."""
        target = self._flow_target_l or 0.0
        litres = tracker.litres(dt_util.utcnow().timestamp())
        if self._flow_fell_back:
            await self._log_event(
                event_type="Flow Meter Not Counting",
                status="WARNING",
                target_mm=0.0, deducted_mm=0.0, runtime=int(round(self._delivered_minutes)),
                notify_phone=True,
                message="meter_not_counting",
                params={"cycle": self._cycle_name(kind), "meter": self.flow_meter_entity or ""},
                level=LEVEL_WARNING,
            )
        elif completed and "limit" in self._flow_end_reasons and target > 0 and litres < FLOW_LOW_SHARE * target:
            await self._log_event(
                event_type="Low Flow",
                status="WARNING",
                target_mm=0.0, deducted_mm=0.0, runtime=int(round(self._delivered_minutes)),
                notify_phone=True,
                message="low_flow",
                params={
                    "cycle": self._cycle_name(kind),
                    "given": units.volume_text(litres, self.imperial),
                    "target": units.volume_text(target, self.imperial),
                },
                level=LEVEL_WARNING,
            )
        if self._flow_fell_back:
            self._flow_used = False  # the amount given is the timed plan's, not the meter's

    def _learn_close_lag(self, now: float) -> None:
        """Litres that went through after the last flow pulse's close command: the next pulses stop
        that much early (a valve takes a moment to close, a meter reports late)."""
        if self._flow is None or self._flow_close_l is None or not self._flow_end_reasons:
            return
        if self._flow_end_reasons[-1] != "volume":
            return
        lag = min(max(self._flow.litres(now) - self._flow_close_l, 0.0), 0.25 * self._flow_last_target_l)
        state = self.store.state
        state.flow_close_lag_l = 0.7 * state.flow_close_lag_l + 0.3 * lag

    @staticmethod
    def meter_litres(value: float, unit: str | None) -> float:
        """Internally litres; a meter reporting gallons, m³, ft³ etc. is
        converted from its own unit (no unit is taken as litres)."""
        if unit and unit != UnitOfVolume.LITERS:
            try:
                return VolumeConverter.convert(value, unit, UnitOfVolume.LITERS)
            except Exception:  # noqa: BLE001 - an unknown unit: use the number as-is
                return value
        return value

    async def _soil_moisture_pct(self) -> float | None:
        """The soil-moisture reading (%) the watering decision may use, or
        None -- "no override, defer to the modeled schedule", never a guess
        of 0% (bone dry) or 100% (saturated), either of which could force a
        wrong decision. See soil_moisture_check for what counts as usable."""
        return self.soil_moisture_reading()

    def soil_moisture_raw(self) -> float | None:
        """Whatever number the probe shows right now, usable or not (for the
        Soil Moisture sensor, which mirrors the probe)."""
        entity_id = self.soil_moisture_entity
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        try:
            return float(state.state) if state else None
        except (TypeError, ValueError):
            return None

    def soil_moisture_check(self) -> tuple[float | None, str | None]:
        """(usable reading, problem). Problem is None for a good reading,
        else "offline" (missing / unavailable / not a number), "implausible"
        (outside 0-100%, or exactly 0: a probe that lost its sensor shows 0
        instead of going unavailable, and real soil never reads exactly 0.0,
        1.8.3) or "stale"; with a problem the reading is None.

        "Stale" = no new report for SOIL_MOISTURE_STALE_SECONDS. That can be
        a device that died without going unavailable -- but MQTT
        (Zigbee2MQTT) and template sensors also never re-report an unchanged
        value, and a probe in soaked soil often sits pinned at one wet value
        for days. So a stale reading is handled by what it says:
        - dry or in range: ignored (a frozen "dry" would force watering at
          every scheduled time);
        - wet: still respected, until wet readings have held a due run back
          for SOIL_WET_HOLD_ALERT_INTERVALS routine intervals -- then the
          schedule takes over (see run_routine_irrigation), and the hold
          starts again from scratch."""
        entity_id = self.soil_moisture_entity
        if not entity_id:
            return None, None
        state = self.hass.states.get(entity_id)
        value = self.soil_moisture_raw()
        if state is None or value is None:
            return None, "offline"
        if not 0.0 < value <= 100.0:
            return None, "implausible"
        reported = getattr(state, "last_reported", None) or state.last_updated
        if (dt_util.utcnow() - reported).total_seconds() > SOIL_MOISTURE_STALE_SECONDS:
            if value >= self.number("soil_moisture_wet_pct") and not self._wet_hold_at_limit():
                return value, None
            return None, "stale"
        return value, None

    def soil_moisture_report_age_hours(self) -> float | None:
        entity_id = self.soil_moisture_entity
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None:
            return None
        reported = getattr(state, "last_reported", None) or state.last_updated
        return round((dt_util.utcnow() - reported).total_seconds() / 3600, 1)

    def _routine_min_pulse(self) -> int:
        """The shortest a routine pulse may be (the zone's setting, whole minutes)."""
        return max(int(round(self.number("routine_min_pulse_minutes"))), 1)

    def _deep_min_pulse(self) -> int:
        """The shortest a deep soak pulse may be (the zone's setting, whole minutes)."""
        return max(int(round(self.number("deep_soak_min_pulse_minutes"))), 1)

    def _routine_buffer(self) -> int:
        """How early the routine counts as due (calc.due_buffer_seconds): 6 h, or
        longer when the last routine run itself took hours."""
        state = self.store.state
        run = state.last_routine_run_seconds if state.last_routine_run_for_ts == state.last_routine_ts else 0.0
        return calc.due_buffer_seconds(ROUTINE_INTERVAL_BUFFER_SECONDS, run)

    def _deep_buffer(self) -> int:
        """The same for the deep soak, from the last deep soak run's length."""
        state = self.store.state
        run = state.last_deep_run_seconds if state.last_deep_run_for_ts == state.last_deep_soak_ts else 0.0
        return calc.due_buffer_seconds(DEEP_SOAK_INTERVAL_BUFFER_SECONDS, run)

    def _remember_run_length(self, started: float, *, deep: bool) -> None:
        """Called as a watering is stamped done: how long it took, for the due buffer."""
        state = self.store.state
        took = max(dt_util.utcnow().timestamp() - started, 0.0)
        state.last_routine_run_seconds, state.last_routine_run_for_ts = took, state.last_routine_ts
        if deep:
            state.last_deep_run_seconds, state.last_deep_run_for_ts = took, state.last_deep_soak_ts

    def _routine_interval_settings(self, root_zone: Any = ...) -> dict[str, int | None]:
        """The two Routine Days Between Waterings settings, and the most days the
        root zone allows (1.8, None while Root Depth is 0), as the keyword
        arguments the calculations take (one place, so the dose, the due check
        and the Status estimate can never read them differently). Pass `root_zone`
        when it is already worked out."""
        if root_zone is ...:
            root_zone = self.root_zone()
        return {
            "normal_interval_days": max(int(round(self.number("routine_interval_days"))), 1),
            "hot_interval_days": max(int(round(self.number("routine_interval_hot_days"))), 1),
            "max_interval_days": root_zone.max_interval_days if root_zone else None,
        }

    def _routine_interval_days(self) -> int:
        """Days between routine waterings now: the hot gap in the hot tier, else the normal one,
        shortened when the root zone can't hold that many days (1.8)."""
        gaps = self._routine_interval_settings()
        return calc.routine_interval_days(
            self.effective_avg_peak_temp(),
            self.number("hot_temp_threshold"),
            gaps["normal_interval_days"],
            gaps["hot_interval_days"],
            gaps["max_interval_days"],
        )

    def _tier_interval_days(self) -> int:
        """The Days Between Waterings setting in use, before the root-zone limit."""
        gaps = self._routine_interval_settings()
        return calc.routine_interval_days(
            self.effective_avg_peak_temp(), self.number("hot_temp_threshold"),
            gaps["normal_interval_days"], gaps["hot_interval_days"],
        )

    def daily_demand_mm(self) -> float:
        """What the plant uses per day, as the routine will water it (any demand model)."""
        weekly = self.et_weekly_target_mm()
        if weekly is None:
            weekly = self.tier_weekly_target_mm()
        return weekly * self.routine_target_scale() / 7.0

    def root_zone(self) -> RootZone | None:
        """The root zone (1.8), or None while Root Depth is 0 (off: the zone waters as before)."""
        taw = calc.root_zone_capacity_mm(
            self.number("soil_holding_mm_per_m"), self.number("root_depth_mm"), self.number("wetted_area_pct")
        )
        if taw is None:
            return None
        etc = self.daily_demand_mm()
        p = calc.allowed_depletion(self.number("allowed_depletion_pct") / 100.0, etc if etc > 0 else 5.0)
        raw = p * taw
        return RootZone(taw, raw, p, etc if etc > 0 else None, calc.capacity_interval_days(raw, etc))

    def deep_soak_target_mm(self) -> float:
        """The Deep Soak Target, never more than the root zone holds (1.8)."""
        target = self.number("deep_soak_target_mm")
        root_zone = self.root_zone()
        return min(target, root_zone.taw_mm) if root_zone else target

    def _wet_hold_days(self) -> float | None:
        since = self.store.state.wet_hold_since_ts
        if since is None:
            return None
        return (dt_util.utcnow().timestamp() - since) / 86400

    def _wet_hold_at_limit(self) -> bool:
        """Wet readings have held a due run back for the alert limit."""
        held = self._wet_hold_days()
        return held is not None and held >= SOIL_WET_HOLD_ALERT_INTERVALS * self._routine_interval_days()

    def soil_moisture_reading(self) -> float | None:
        """The usable reading only -- see soil_moisture_check."""
        return self.soil_moisture_check()[0]

    def soil_moisture_status(self) -> str | None:
        """What the soil-moisture sensor means for the next routine run
        (see calc.soil_moisture_status) -- or why it's being ignored
        (offline / stale / implausible, the schedule then decides). None
        when the zone has no probe."""
        if not self.soil_moisture_entity:
            return None
        value, problem = self.soil_moisture_check()
        if problem is not None:
            return problem
        return calc.soil_moisture_status(
            value,
            self.number("soil_moisture_dry_pct"),
            self.number("soil_moisture_wet_pct"),
        )

    def deficit(self) -> tuple[float, str]:
        """Deficit mode's share of the routine dose right now, and why --
        see calc.deficit_factor."""
        state = self.store.state
        return calc.deficit_factor(
            enabled=state.deficit_enabled,
            water_pct=self.number("deficit_water_pct"),
            until_ts=state.deficit_until_ts,
            now_ts=dt_util.utcnow().timestamp(),
            avg_peak_temp=self.effective_avg_peak_temp(),
            hot_threshold=self.number("hot_temp_threshold"),
            moisture_pct=self.soil_moisture_reading(),
            dry_pct=self.number("soil_moisture_dry_pct"),
            growth_ramp=self.growth_ramp_fraction(),
            # A sensor with no real reading on record: the fallback is only
            # a guess, so the heat guard can't be trusted -- full dose. (A
            # zone without a sensor uses its manual value as given.)
            temp_unavailable=self.watering_temp()[1] == "fallback",
        )

    def routine_target_scale(self) -> float:
        """Everything that scales the routine weekly target: the growth
        ramp, deficit mode, and the mulch adjustment (1.0 unless this zone
        is marked "Not Mulched" -- see const.py's MULCH_STATUS_*)."""
        return self.growth_ramp_fraction() * self.deficit()[0] * self.mulch_factor()

    def routine_next_estimate(self) -> tuple[float | None, str]:
        """When the next routine run is expected, and what decides it:
        "schedule" (interval and rain dry-down), "soil_dry" (a dry reading
        waters at the next scheduled time, once any rain dry-down is over),
        "soil_wet" (held until the soil dries -- can't be dated), or
        "never_run" (no history to project from)."""
        state = self.store.state
        if state.last_routine_ts is None:
            return None, "never_run"
        status = self.soil_moisture_status()
        if status == "wet":
            return None, "soil_wet"
        est = calc.estimate_next_irrigation(
            last_routine_ts=state.last_routine_ts,
            last_significant_rain_ts=state.last_significant_rain_ts or 0.0,
            avg_peak_temp=self.effective_avg_peak_temp(),
            hot_threshold=self.number("hot_temp_threshold"),
            routine_drydown_days=self.number("routine_drydown_days"),
            **self._routine_interval_settings(),
        ).next_ts
        if status == "dry":
            now_ts = dt_util.utcnow().timestamp()
            drydown_end = (state.last_significant_rain_ts or 0.0) + self.number("routine_drydown_days") * 86400
            return max(now_ts, drydown_end), "soil_dry"
        return est, "schedule"

    async def _check_deficit_end(self) -> None:
        """Deficit mode switches itself off once its end date has passed."""
        state = self.store.state
        if not state.deficit_enabled or state.deficit_until_ts is None:
            return
        if dt_util.utcnow().timestamp() < state.deficit_until_ts:
            return
        state.deficit_enabled = False
        state.deficit_until_ts = None
        await self.store.async_save()
        await self._log_event(
            event_type="Deficit Mode Ended",
            status="Info",
            target_mm=0.0,
            deducted_mm=0.0,
            runtime=0,
            notify_phone=True,
            message="deficit_ended",
        )

    @property
    def _pump_lock_key(self) -> str:
        """Which physical pump this zone's valve draws from, for
        _get_pump_lock below. Explicit pump_id (const.py's CONF_PUMP_ID)
        always wins when set -- it's the only way to correctly group zones
        that share a pump but don't have a wattage sensor on it (or only
        one of them does), and the only way to tell two zones with the
        *same* pump_power_entity apart if that ever turns out not to mean
        "same pump" for some setup. Falling back to pump_power_entity next
        preserves the original behavior for zones that already relied on
        "same sensor = same pump" before pump_id existed. Falling back to
        this zone's own entry_id last (never a bare None) matters just as
        much as the pump_id case: without it, every zone that simply has no
        pump-power sensor configured would collide on the same key and be
        wrongly serialized with every other sensorless zone, even on
        completely independent pumps."""
        os_controller = zone_valve.opensprinkler_controller(self.hass, self.valve_entity) if self.valve_entity else None
        # An OpenSprinkler controller runs one station at a time: its zones take turns like zones on a pump.
        return self.pump_id or (f"__opensprinkler_{os_controller}" if os_controller else None) or self.pump_power_entity or f"__zone_{self.entry.entry_id}"

    def _get_pump_lock(self) -> asyncio.Lock:
        """A lock keyed by _pump_lock_key, shared across every zone (config
        entry) that resolves to the same key. Two zones on independent
        pumps never touch each other's lock (different keys) and so never
        wait on each other; two zones that share a physical pump get
        automatically serialized here instead of opening two valves on the
        same pump at once, which would skew both zones' flow-rate
        calibration. Deliberately stored under its own hass.data key, not
        nested inside hass.data[DOMAIN] (which holds the entry_id -> controller
        map) -- async_unload_entry checks `if not hass.data[DOMAIN]` to decide
        whether to deregister services, and a stray lock left in that same
        dict would make it permanently non-falsy."""
        locks: dict[str, asyncio.Lock] = self.hass.data.setdefault(f"{DOMAIN}_pump_locks", {})
        return locks.setdefault(self._pump_lock_key, asyncio.Lock())

    async def _run_pulses(
        self,
        *,
        count: int,
        pulse_minutes: float,
        rest_minutes: int,
        min_pump_watts: float,
        kind: str,
        target_mm_for_log: float,
        deducted_mm_for_log: float,
        runtime_for_log: int,
    ) -> bool:
        """Acquires this zone's pump lock (queuing behind another zone
        mid-cycle on a shared pump, running immediately if the pump is
        independent or free), applies the pump preamble/postamble delays,
        and runs the actual pulses. See `_execute_pulses` for the pulse
        loop itself. Returns True only for a cycle that ran to the end."""
        if self._stopping:
            return False
        pump_lock = self._get_pump_lock()
        self._pump_handed_over = False
        self._audit_not_before = None
        # What's running, for the Status sensor -- from the pump wait until
        # the run ends, however it ends.
        self._cycle_kind = kind
        self._waiting_pump_kind = kind
        self._notify_status()
        try:
            try:
                acquired = await self._acquire_pump(pump_lock)
            finally:
                self._waiting_pump_kind = None
                self._notify_status()
            if not acquired:
                if self._pause_stops(kind) and self.store.state.lock_on:
                    # Queued for the pump when Pause went on: the valve never
                    # opened, so the lock can go straight away.
                    await self._set_lock(False)
                return False
            try:
                if self._stopping:
                    return False
                return await self._run_pulses_holding_pump(
                    count=count,
                    pulse_minutes=pulse_minutes,
                    rest_minutes=rest_minutes,
                    min_pump_watts=min_pump_watts,
                    kind=kind,
                    target_mm_for_log=target_mm_for_log,
                    deducted_mm_for_log=deducted_mm_for_log,
                    runtime_for_log=runtime_for_log,
                )
            finally:
                if not self._pump_handed_over:  # (valve overlap already gave it to the next zone)
                    pump_lock.release()
        finally:
            self._cycle_kind = ""
            self._flow_target_l = None  # set by a watering for its own run only
            self._notify_status()

    async def _acquire_pump(self, pump_lock: asyncio.Lock) -> bool:
        """Takes the (possibly shared) pump lock. While queued behind another
        zone, an abort, reload or shutdown of THIS zone gives up the place
        in the queue instead of waiting out the other zone's whole cycle.
        Always queued this way -- even an apparently free lock may already
        be promised to a woken waiter."""
        acquire = asyncio.ensure_future(pump_lock.acquire())
        waker = asyncio.ensure_future(self._abort_or_paused(self._watering_cycle))
        try:
            await asyncio.wait({acquire, waker}, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            # Cancelled right as the pump came free: hand it back, or it
            # would stay locked for every zone on this pump for good.
            if acquire.done() and not acquire.cancelled() and acquire.exception() is None:
                pump_lock.release()
            else:
                acquire.cancel()
            raise
        finally:
            waker.cancel()
        if not acquire.done():
            acquire.cancel()
            return False
        if acquire.cancelled() or acquire.exception() is not None:
            return False
        if self._stopping or self.store.state.abort_on or self._pause_stops(self._cycle_kind):
            pump_lock.release()
            return False
        return True

    async def _run_pulses_holding_pump(
        self,
        *,
        count: int,
        pulse_minutes: float,
        rest_minutes: int,
        min_pump_watts: float,
        kind: str,
        target_mm_for_log: float,
        deducted_mm_for_log: float,
        runtime_for_log: int,
    ) -> bool:
        self._opened_this_run = False
        self._open_refused = False
        if self.store.state.high_flow_latch:
            await self._set_lock(False)  # nothing was opened
            await self._log_event(
                event_type=f"{kind} Refused (Burst Pipe Latch)",
                status="WARNING",
                target_mm=target_mm_for_log,
                deducted_mm=deducted_mm_for_log,
                runtime=0,
                notify_phone=True,
                message="zone_latched",
                params={"cycle": self._cycle_name(kind)},
                level=LEVEL_WARNING,
            )
            return False
        preamble = self.number("pump_preamble_seconds")
        # The zone before this one handed the pump over with its valve still
        # open (valve overlap): the pump is already running, no warm-up.
        handovers = self.hass.data.get(PUMP_HANDOVER_KEY, {})
        handover = handovers.get(self._pump_lock_key)
        pump_running = handover is not None and self.entry.entry_id in handover["zones"]
        if pump_running:
            handovers.pop(self._pump_lock_key, None)
            # The zone before is still open for a moment: the pump's power says nothing
            # about this zone's own valve until it has closed.
            self._audit_not_before = handover["until"]
        master = self._master()
        if master is not None:
            # 1.8: the master valve opens before the pump starts and the zone valve opens.
            try:
                await master.async_acquire(self)
            except master_valve.MasterValveClosed as err:
                await self._set_lock(False)  # nothing was opened
                await self._log_event(
                    event_type=f"{kind} Refused (Master Valve Closed)",
                    status="WARNING",
                    target_mm=target_mm_for_log,
                    deducted_mm=deducted_mm_for_log,
                    runtime=0,
                    notify_phone=True,
                    message="master_valve_refused",
                    params={"cycle": self._cycle_name(kind), "valve": master.entity_id, "reason": self._master_reason_text(str(err))},
                    level=LEVEL_WARNING,
                )
                return False
        try:
            completed = await self._run_pulses_behind_master(
                preamble=0.0 if pump_running else preamble,
                count=count,
                pulse_minutes=pulse_minutes,
                rest_minutes=rest_minutes,
                min_pump_watts=min_pump_watts,
                kind=kind,
                target_mm_for_log=target_mm_for_log,
                deducted_mm_for_log=deducted_mm_for_log,
                runtime_for_log=runtime_for_log,
            )
            if master is not None and completed and kind == "Routine Irrigation" and self._master_test_wanted(master):
                await self._master_self_test(master)
            return completed
        finally:
            if master is not None:
                valve = self._cycle_valve or self.store.state.lock_valve or self.valve_entity
                # A valve that was offline and never opened is not "not confirmed closed": it must not
                # close the shared master for every other zone (1.8.3).
                closed = True if (self._open_refused or not valve) else await self._valve_confirmed_closed(valve)
                await master.async_release(self, valve_closed=closed)

    def _master_test_wanted(self, master: master_valve.MasterValve) -> bool:
        """The monthly self-test runs now: a zone that can tell (flow meter or pump power), the last
        run on the master, nothing waiting for the pump, and nothing stopping the zone."""
        if not (self.flow_meter_entity or (self.pump_power_entity and self.number("pump_min_watts") > 0)):
            return False
        if master.holders != {self.entry.entry_id} or master.latched or self._pump_handed_over:
            return False
        if self._stopping or self.store.state.abort_on or self.paused or self._zones_waiting_on_my_pump():
            return False
        return master.test_due(dt_util.utcnow().timestamp())

    async def master_valve_checked(self) -> None:
        """The "Master Valve Checked" button: the person fixed or checked the backup valve, so its
        last self-test is forgotten and the next routine watering tests it again."""
        master = self._master()
        if master is None:
            return
        await master.async_clear_test()
        self._notify_status()
        await self._log_event(
            event_type="Master Valve Checked",
            status="INFO",
            target_mm=0.0,
            deducted_mm=0.0,
            runtime=0,
            notify_phone=False,
            phone_title="",
            phone_msg="",
        )

    async def _master_self_test(self, master: master_valve.MasterValve) -> None:
        """Close the master, open this zone's valve for half a minute and check that no water flows
        and the pump stops. The zone valve is closed again whatever happens (and confirmed closed by
        the master's release after this)."""
        valve = self._cycle_valve or self.valve_entity
        passed = None
        try:
            if not await master.async_close_for_test():
                _LOGGER.warning("%s: master valve self-test skipped: %s did not report closed", self.entry.title, master.entity_id)
                return
            await zone_valve.async_open(
                self.hass, valve, master_valve.TEST_SETTLE_SECONDS + master_valve.TEST_MEASURE_SECONDS + OPEN_RUN_MARGIN_SECONDS
            )
            await self._pause(master_valve.TEST_SETTLE_SECONDS)  # the pipe after it drains, the pump builds pressure
            if self._stopping or self.store.state.abort_on or self._paused_event.is_set():
                return  # a pause cuts the waits short: no verdict from a reading that was not waited for
            start = master_valve.test_reading(self)
            await self._pause(master_valve.TEST_MEASURE_SECONDS)
            if self._stopping or self.store.state.abort_on or self._paused_event.is_set():
                return
            passed = master_valve.test_passed(self, start)
        except Exception:  # noqa: BLE001 - a failed test must never leave the zone valve open
            _LOGGER.exception("%s: master valve self-test stopped by an error", self.entry.title)
        finally:
            await self._close_cycle_valve()
        if passed is None:
            return
        await master.async_record_test(passed, dt_util.utcnow().timestamp())
        await self._log_event(
            event_type="Master Valve Test " + ("Passed" if passed else "Failed"),
            status="OK" if passed else "CRITICAL",
            target_mm=0.0,
            deducted_mm=0.0,
            runtime=0,
            notify_phone=not passed,
            message=None if passed else "master_valve_test_failed",
            params={"valve": master.entity_id},
            level=LEVEL_WARNING,
            always_notify=not passed,  # a backup valve that doesn't hold: even with Notifications off
        )

    async def _run_pulses_behind_master(
        self,
        *,
        preamble: float,
        count: int,
        pulse_minutes: float,
        rest_minutes: int,
        min_pump_watts: float,
        kind: str,
        target_mm_for_log: float,
        deducted_mm_for_log: float,
        runtime_for_log: int,
    ) -> bool:
        if preamble > 0:
            await self._pause(preamble)

        self._run_liters = None
        self._flow_used = False
        self._flow_fell_back = False
        self._flow_end_reasons = []
        self._high_flow_closed = False
        unsub_flow = self._start_flow_tracker()
        try:
            completed = await self._execute_pulses(
                count=count,
                pulse_minutes=pulse_minutes,
                rest_minutes=rest_minutes,
                min_pump_watts=min_pump_watts,
                kind=kind,
                target_mm_for_log=target_mm_for_log,
                deducted_mm_for_log=deducted_mm_for_log,
                runtime_for_log=runtime_for_log,
            )
            if (self._measuring or self._flow_used) and self._flow is not None and not self._stopping:
                # A meter that reports every so often may not have counted the
                # last of the water yet: wait for its next report (up to a minute).
                await self._wait_for_state_change(self.flow_meter_entity, FLOW_METER_SETTLE_SECONDS)
        finally:
            if unsub_flow is not None:
                unsub_flow()
        tracker, self._flow = self._flow, None
        if tracker is not None and self._flow_target_l is not None:
            await self._report_flow_delivery(kind, tracker, completed)
        if tracker is not None:
            delta_liters = tracker.litres(dt_util.utcnow().timestamp())
            self._run_liters = delta_liters
            self.store.state.last_cycle_water_liters = delta_liters
            if kind in ("Deep Soak", "Routine Irrigation"):
                self.store.state.summary_liters += delta_liters  # watering, not service water
            await self.store.async_save()
            # Only meaningful for a cycle that actually ran to
            # completion -- an aborted cycle legitimately may not have
            # moved any water, and that's not a flow-meter problem.
            if completed and delta_liters <= 0.0 and not self._measuring and not self._flow_fell_back:  # (said already)
                await self._log_event(
                    event_type="No Flow Detected",
                    status="WARNING",
                    target_mm=target_mm_for_log,
                    deducted_mm=deducted_mm_for_log,
                    runtime=runtime_for_log,
                    notify_phone=True,
                    message="no_flow",
                    params={"cycle": self._cycle_name(kind)},
                    level=LEVEL_WARNING,
                )

        postamble = self.number("pump_postamble_seconds")
        if postamble > 0 and not self._stopping and not self._pump_handed_over:
            # Runs whether or not the cycle completed cleanly -- the
            # valve is already closed either way, and the point is
            # letting pressure settle before the next zone queued on
            # this same pump opens its own valve. A reload or shutdown cuts
            # it short, so a finished cycle is still recorded as finished.
            await self._pause(postamble)
        return completed

    async def _execute_pulses(
        self,
        *,
        count: int,
        pulse_minutes: float,
        rest_minutes: int,
        min_pump_watts: float,
        kind: str,
        target_mm_for_log: float,
        deducted_mm_for_log: float,
        runtime_for_log: int,
    ) -> bool:
        """Runs `count` on/wait/off pulses. Returns True if completed, False
        if it ended early -- and however it ends early (power-loss abort,
        rain, a reload or shutdown, an error, a cancel) the valve that was
        opened is closed here, while this zone still holds the pump, and
        the minutes already given count toward today's safety cap."""
        # The valve this cycle opens. A reload can change the zone's valve
        # setting mid-cycle; it's still THIS valve that must be closed.
        self._cycle_valve = self.store.state.lock_valve or self.valve_entity
        self._cycle_kind = kind
        self._delivered_minutes = 0.0
        self._open_seconds = 0.0
        self._pump_check_seconds = 0.0
        self._pulse_started_ts = None
        self._last_outcome = None
        outcome = None
        try:
            outcome = await self._execute_pulse_loop(
                count=count,
                pulse_minutes=pulse_minutes,
                rest_minutes=rest_minutes,
                min_pump_watts=min_pump_watts,
                kind=kind,
                target_mm_for_log=target_mm_for_log,
                deducted_mm_for_log=deducted_mm_for_log,
                runtime_for_log=runtime_for_log,
            )
        except asyncio.CancelledError:
            # Torn down from outside mid-cycle (e.g. an automation in
            # restart mode, a stopped script): never leave the valve open.
            # The lock is dealt with in _tracked_run.
            await self._close_cycle_valve()
            self._count_partial_run()
            await self.store.async_save()
            raise
        except Exception as err:  # noqa: BLE001 - e.g. the valve switch is offline
            _LOGGER.exception("%s: %s stopped by an error", self.entry.title, kind)
            closed = await self._close_cycle_valve()
            self._count_partial_run()
            if closed:
                # Free the lock now rather than blocking every run for 3
                # hours; not counted as a run, so the next one tries again.
                await self._set_lock(False)
            else:
                # The valve may still be open: keep the lock, so the
                # stuck-valve and stale-lock watchdogs stay in charge.
                await self.store.async_save()
            await self._log_event(
                event_type=f"{kind} Error",
                status="ERROR",
                target_mm=target_mm_for_log,
                deducted_mm=deducted_mm_for_log,
                runtime=int(round(self._delivered_minutes)),
                notify_phone=True,
                message="cycle_error_closed" if closed else "cycle_error_open",
                params={"cycle": self._cycle_name(kind), "error": str(err), "valve": self._cycle_valve},
                level=LEVEL_WARNING,
                always_notify=not closed,  # a valve that may still be open: even with Notifications off
            )
            return False
        finally:
            # However a pulse ends, a stale pulse length must never stretch
            # the stuck-valve limit for a later, unrelated valve-on.
            self._expected_pulse_minutes = None

        self._last_outcome = outcome
        if outcome == _DONE:
            return True
        self._count_partial_run()
        await self.store.async_save()
        if outcome == _PAUSED:
            await self._set_lock(False)  # the valve is confirmed closed
            await self._log_event(
                event_type=f"{kind} Stopped (Paused)",
                status="Interrupted",
                target_mm=target_mm_for_log,
                deducted_mm=deducted_mm_for_log,
                runtime=int(round(self._delivered_minutes)),
            )
        if outcome == _HIGH_FLOW and self._high_flow_closed:
            await self._set_lock(False)  # closed: the next run may try again (the master stays latched)
        if outcome == _STOPPED:
            await self._log_event(
                event_type=f"{kind} Interrupted",
                status="Interrupted",
                target_mm=target_mm_for_log,
                deducted_mm=deducted_mm_for_log,
                runtime=int(round(self._delivered_minutes)),
                notify_phone=False,
                phone_title="",
                phone_msg="",
            )
        return False

    async def _execute_pulse_loop(
        self,
        *,
        count: int,
        pulse_minutes: float,
        rest_minutes: int,
        min_pump_watts: float,
        kind: str,
        target_mm_for_log: float,
        deducted_mm_for_log: float,
        runtime_for_log: int,
    ) -> str:
        valve = self._cycle_valve
        # 1.8: watering by the flow meter: each pulse ends when its share of the litres is through.
        flow_target = self._flow_target_l if kind in ("Deep Soak", "Routine Irrigation") and self._flow is not None else None
        limit_minutes = self._flow_pulse_limit_minutes(kind, pulse_minutes, count) if flow_target is not None else pulse_minutes
        self._flow_close_l = None
        for index in range(1, count + 1):
            if self._stopping:
                return _STOPPED
            if self.store.state.abort_on:
                _LOGGER.warning("%s: aborted by power-loss watchdog before pulse %d", kind, index)
                return _ABORTED
            if index > 1 and kind != SERVICE_RUN_KIND and await self._stopped_by_rain(
                kind=kind,
                target_mm_for_log=target_mm_for_log,
                deducted_mm_for_log=deducted_mm_for_log,
                runtime_for_log=runtime_for_log,
            ):
                return _RAIN
            if index > 1 and kind == "Routine Irrigation" and await self._stopped_by_wet_soil(
                kind=kind,
                target_mm_for_log=target_mm_for_log,
                deducted_mm_for_log=deducted_mm_for_log,
                runtime_for_log=runtime_for_log,
            ):
                return _SOIL

            if kind == SERVICE_RUN_KIND and self._service_stop.is_set():
                return _USER_STOPPED
            if self._pause_stops(kind):
                return _PAUSED
            flow_pulse = flow_target is not None and not self._flow_fell_back
            if flow_pulse:
                self._learn_close_lag(dt_util.utcnow().timestamp())
            self._expected_pulse_minutes = limit_minutes if flow_pulse else pulse_minutes
            self._pulse_started_ts = dt_util.utcnow().timestamp()
            try:
                await zone_valve.async_open(
                    self.hass, valve, (limit_minutes if flow_pulse else pulse_minutes) * 60 + OPEN_RUN_MARGIN_SECONDS,
                    confirm=True,
                )
            except Exception as err:
                self._pulse_started_ts = None  # it never started: no watering time to count
                if isinstance(err, zone_valve.ValveUnavailable) and not self._opened_this_run:
                    self._open_refused = True
                raise
            self._opened_this_run = True

            # The pump-power audit only makes sense when a pump-power
            # sensor is actually configured -- without one, _pump_watts()
            # would always read 0.0, which would otherwise warn on every
            # single pulse about a "low" reading that was never real to
            # begin with. Skipping cleanly here (not by making the
            # threshold trivially pass) means no wasted 45s wait either.
            if self.pump_power_entity and not self._stopping and not self.store.state.abort_on:
                # wait_template pump-power check, timeout 45s, continue_on_timeout
                check_started = dt_util.utcnow().timestamp()
                if self._audit_not_before is not None:
                    delay = self._audit_not_before - check_started
                    self._audit_not_before = None
                    if delay > 0:
                        await self._pause(delay)
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(
                        self._wait_for_pump_watts_or_abort(min_pump_watts, service=kind == SERVICE_RUN_KIND),
                        timeout=PUMP_POWER_WAIT_TIMEOUT_SECONDS,
                    )
                self._pump_check_seconds = max(dt_util.utcnow().timestamp() - check_started, 0.0)
                if (
                    not self._stopping
                    and not self.store.state.abort_on
                    and not (kind == SERVICE_RUN_KIND and self._service_stop.is_set())
                    and await self._pump_watts() < min_pump_watts
                ):
                    await self._log_event(
                        event_type="Low Pump Power Audit",
                        status="WARNING",
                        target_mm=target_mm_for_log,
                        deducted_mm=deducted_mm_for_log,
                        runtime=runtime_for_log,
                        notify_phone=True,
                        message="low_pump_power",
                        params={"cycle": self._cycle_name(kind), "pulse": index, "watts": f"{await self._pump_watts():.0f}"},
                        level=LEVEL_WARNING,
                    )

            # wait_template: abort flag on, timeout pulse_minutes, continue_on_timeout
            if not self._stopping and not self.store.state.abort_on and flow_pulse:
                now = dt_util.utcnow().timestamp()
                remaining = max(flow_target - self._flow.litres(now), 0.0)
                self._flow_last_target_l = remaining / (count - index + 1)  # a short pulse is made up later
                self._flow_used = True
                end = await self._wait_pulse_volume(self._flow_last_target_l, limit_minutes * 60)
                self._flow_end_reasons.append(end)
                if end == "high_flow":
                    await self._stop_for_high_flow(kind, valve)
                    self._end_pulse(limit_minutes, full=False)
                    return _HIGH_FLOW
                if end == "meter_silent":
                    # The rest of the run goes by time: this pulse finishes its planned minutes.
                    self._flow_fell_back = True
                    elapsed = dt_util.utcnow().timestamp() - self._pulse_started_ts
                    await self._wait_pulse(max(pulse_minutes * 60 - elapsed, 0.0), service=False)
            elif not self._stopping and not self.store.state.abort_on:
                await self._wait_pulse(pulse_minutes * 60, service=kind == SERVICE_RUN_KIND)

            if kind == SERVICE_RUN_KIND and self._service_stop.is_set() and not (
                self._stopping or self.store.state.abort_on
            ):
                # Switched off by the person: a normal end for a service run --
                # once the valve confirms it's closed. If it doesn't, this is
                # an error (keeps the lock, alerts), not a clean stop.
                self._expected_pulse_minutes = None
                if not await self._close_cycle_valve():
                    raise HomeAssistantError(f"{valve} did not confirm it closed")
                self._end_pulse(pulse_minutes, full=False)
                return _USER_STOPPED

            if self._pause_stops(kind) and not (self._stopping or self.store.state.abort_on):
                # Paused mid-pulse: close now. A valve that doesn't confirm
                # is an error (keeps the lock, alerts), like a service stop.
                self._expected_pulse_minutes = None
                if not await self._close_cycle_valve():
                    raise HomeAssistantError(f"{valve} did not confirm it closed")
                self._end_pulse(pulse_minutes, full=False)
                return _PAUSED

            if self._stopping or self.store.state.abort_on:
                self._expected_pulse_minutes = None
                await self._close_cycle_valve()
                self._end_pulse(pulse_minutes, full=False)
                if self._stopping:
                    return _STOPPED
                _LOGGER.warning("%s: aborted by power-loss watchdog during pulse %d", kind, index)
                return _ABORTED

            self._expected_pulse_minutes = None
            overlap = await self._overlap_with_next_zone(kind) if index == count else 0.0
            await zone_valve.async_close(self.hass, valve)
            if not await self._valve_confirmed_closed(valve):
                # A close that was accepted but not obeyed is an error (keeps the lock, alerts, closes
                # again), not a finished pulse (1.8.3). Same as a paused or stopped pulse.
                raise HomeAssistantError(f"{valve} did not confirm it closed")
            if flow_pulse:
                self._end_pulse(limit_minutes, full=False)  # the time it was really open, up to the limit
                self._flow_close_l = self._flow.litres(dt_util.utcnow().timestamp())
            else:
                self._end_pulse(pulse_minutes, full=True)
            self._open_seconds += overlap

            if index < count:
                await self._pause(rest_minutes * 60)
        return _DONE

    def _zones_waiting_on_my_pump(self) -> "list[ZoneFlowController]":
        """The other zones queued for the pump this zone is running on."""
        key = self._pump_lock_key
        return [
            other
            for other in self.hass.data.get(DOMAIN, {}).values()
            if isinstance(other, ZoneFlowController)
            and other is not self
            and other._pump_lock_key == key
            and other._waiting_pump_kind
        ]

    async def _overlap_with_next_zone(self, kind: str) -> float:
        """Valve overlap: at the end of its last pulse, a zone whose pump has
        another zone waiting hands the pump over now and keeps its own valve
        open for the Valve Overlap seconds, so the next zone's valve opens
        before this one closes and the pump never pushes against shut valves.
        Returns the seconds it kept the valve open (0: no overlap). Only a
        watering cycle, never a service run or a flow measurement, and never
        when nothing is waiting."""
        seconds = self.number("valve_overlap_seconds")
        if seconds <= 0 or kind not in ("Deep Soak", "Routine Irrigation") or self._measuring:
            return 0.0
        if self._stopping or self.store.state.abort_on:
            return 0.0
        waiting = self._zones_waiting_on_my_pump()
        if not waiting:
            return 0.0
        # One meter for both zones: the few seconds of overlap water show in both zones' litres. Too
        # little to matter, and it is never counted as watering time (only toward the daily cap).
        pump_lock = self._get_pump_lock()
        handovers = self.hass.data.setdefault(PUMP_HANDOVER_KEY, {})
        started = dt_util.utcnow().timestamp()
        if pump_lock.locked() and not self._pump_handed_over:
            self._pump_handed_over = True
            # Whichever of the waiting zones gets the pump first takes this: it skips its
            # warm-up (the pump is running) and holds its pump-power audit until we close.
            handovers[self._pump_lock_key] = {"zones": {z.entry.entry_id for z in waiting}, "until": started + seconds}
            pump_lock.release()
        try:
            await self._pause(seconds)
        finally:
            handovers.pop(self._pump_lock_key, None)  # nobody took it: not for a later run
        open_for = max(dt_util.utcnow().timestamp() - started, 0.0)
        self.store.state.today_runtime_minutes += open_for / 60.0  # the valve was open: it counts toward the daily cap
        return open_for

    async def _wait_pulse(self, seconds: float, *, service: bool) -> None:
        """The open-valve wait of a pulse: ends early on an abort, a reload
        or shutdown, or -- for a service run -- the person switching it off.
        (Kept as one wait_for with the pulse length as its timeout, like
        every pulse wait.)"""
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._abort_or_service_stop(service), timeout=seconds)

    @property
    def _watering_cycle(self) -> bool:
        """The cycle running now is a deep soak or routine (which Pause
        stops), not a service run or test pulse (which it doesn't)."""
        return self._cycle_kind in ("Deep Soak", "Routine Irrigation")

    def _pause_stops(self, kind: str) -> bool:
        """Pause stops watering cycles, never a service run or test pulse."""
        return self._paused_event.is_set() and kind in ("Deep Soak", "Routine Irrigation")

    async def _abort_or_paused(self, watering: bool) -> None:
        """Wakes on an abort -- or, for a watering cycle, on Pause."""
        if not watering:
            await self._abort_event.wait()
            return
        waiters = {asyncio.ensure_future(self._abort_event.wait()), asyncio.ensure_future(self._paused_event.wait())}
        try:
            await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiter in waiters:
                waiter.cancel()

    async def _abort_or_service_stop(self, service: bool) -> None:
        if not service:
            await self._abort_or_paused(self._watering_cycle)
            return
        waiters = {
            asyncio.ensure_future(self._abort_event.wait()),
            asyncio.ensure_future(self._service_stop.wait()),
        }
        try:
            await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiter in waiters:
                waiter.cancel()

    def _end_pulse(self, pulse_minutes: float, *, full: bool) -> None:
        """Adds the pulse just ended to the minutes this cycle has given."""
        if self._pulse_started_ts is None:
            return
        if full:
            # The pulse itself plus the pump-power check before it, when
            # the valve was already open.
            self._open_seconds += pulse_minutes * 60 + self._pump_check_seconds
        else:
            self._open_seconds += max(dt_util.utcnow().timestamp() - self._pulse_started_ts, 0.0)
        self._pump_check_seconds = 0.0
        if full:
            given = pulse_minutes
        else:
            elapsed = (dt_util.utcnow().timestamp() - self._pulse_started_ts) / 60.0
            given = min(max(elapsed, 0.0), pulse_minutes)
        self._delivered_minutes += given
        self._pulse_started_ts = None

    def _count_partial_run(self) -> None:
        """A cycle that ended early isn't counted as a run (the next one
        decides again), but the water it did give counts toward today's
        daily safety cap -- otherwise an early stop plus a re-run could go
        past it. Counted once; the caller saves."""
        if self._pulse_started_ts is not None:
            # Ended mid-pulse by an exception or cancel.
            elapsed = (dt_util.utcnow().timestamp() - self._pulse_started_ts) / 60.0
            self._delivered_minutes += max(elapsed, 0.0)
            self._pulse_started_ts = None
        self.store.state.today_runtime_minutes += self._delivered_minutes

    async def _close_cycle_valve(self) -> bool:
        """Best-effort close of the valve this cycle opened, for every early
        exit. Sends turn_off even if the valve already reports "off" -- a
        real device can report its state a moment after the command, so
        "off" right after a turn_on may simply not have caught up yet.
        Returns True once the valve is confirmed not open; if even this
        fails, the stuck-valve watchdog is still armed for it."""
        valve = self._cycle_valve or self.valve_entity
        state = zone_valve.get_state(self.hass, valve)
        if state is None or state.state == "unavailable":
            return state is None
        try:
            await zone_valve.async_close(self.hass, valve)
        except Exception:  # noqa: BLE001 - last line of defence, must not raise
            _LOGGER.exception("%s: could not close valve %s", self.entry.title, valve)
            return False
        return await self._valve_confirmed_closed(valve)

    async def _valve_confirmed_closed(self, valve: str, seconds: float = VALVE_CLOSE_CONFIRM_SECONDS) -> bool:
        """Waits briefly for a valve that was just told to close to report
        it -- some devices take a few seconds to confirm. A valve that reports
        unavailable or unknown is not confirmed: it may still be open, so its
        lock stays for the power-loss and stale-lock watchdogs."""
        waited = 0.0
        if zone_valve.is_opensprinkler_station(self.hass, valve):
            seconds = max(seconds, zone_valve.OS_CLOSE_CONFIRM_SECONDS)  # a polled sensor: it updates when it is next read
        while True:
            state = zone_valve.get_state(self.hass, valve)
            if state is None or zone_valve.is_closed(state):
                return True
            # A motorised valve reports "closing" for up to half a minute: it is still on its way.
            limit = max(seconds, VALVE_CLOSING_CONFIRM_SECONDS) if state.state == "closing" else seconds
            if waited >= limit:
                return False
            await asyncio.sleep(0.5)
            waited += 0.5

    async def _wait_for_state_change(self, entity_id: str | None, seconds: float) -> None:
        """Until `entity_id` reports a new state, or `seconds` pass."""
        if not entity_id:
            return
        changed = asyncio.Event()

        @callback
        def _changed(_event) -> None:
            changed.set()

        unsub = async_track_state_change_event(self.hass, [entity_id], _changed)
        sleeper = asyncio.ensure_future(asyncio.sleep(seconds))
        waiter = asyncio.ensure_future(changed.wait())
        try:
            await asyncio.wait({sleeper, waiter}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            sleeper.cancel()
            waiter.cancel()
            unsub()

    async def _pause(self, seconds: float) -> None:
        """A wait inside a cycle (soak gap between pulses, pump preamble),
        cut short by an abort, reload or shutdown -- a stopped cycle mustn't
        sit on a shared pump for the rest of a long gap."""
        sleeper = asyncio.ensure_future(asyncio.sleep(seconds))
        wakers = {asyncio.ensure_future(self._abort_or_paused(self._watering_cycle))}
        if self._service_active:  # a manual watering in pulses: the person can stop it in the soak
            wakers.add(asyncio.ensure_future(self._service_stop.wait()))
        try:
            await asyncio.wait({sleeper, *wakers}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            sleeper.cancel()
            for waker in wakers:
                waker.cancel()

    async def _stopped_by_rain(
        self,
        *,
        kind: str,
        target_mm_for_log: float,
        deducted_mm_for_log: float,
        runtime_for_log: int,
    ) -> bool:
        """Before each later pulse: the same 30-minute rain check that can
        cancel a cycle before it starts. Rain that arrives mid-cycle stops
        the rest of it. Not counted as a run -- the next scheduled run
        decides again with this rain taken into account."""
        hold = self._hold_reason()
        if hold is not None:
            # The weather turned against the cycle after it started (1.8.3): frost, a rain sensor that
            # now reads wet, or wind on a sprinkler zone. The same guards that stop a cycle from
            # starting stop the rest of it. A manual press of Run Now never gets here (service run),
            # and rain and wind never hold it (_hold_reason).
            reason, _numbers = hold
            given = int(round(self._delivered_minutes))
            await self._set_lock(False)
            await self._log_event(
                event_type=f"{kind} Stopped ({reason.title()})",
                status="Stopped",
                target_mm=target_mm_for_log,
                deducted_mm=deducted_mm_for_log,
                runtime=given,
                notify_phone=True,
                message="stopped_by_hold",
                params={
                    "cycle": self._cycle_name(kind),
                    "given": given,
                    "planned": runtime_for_log,
                    "reason": self._msg(f"notify.stopped_by_hold_reason.{reason}"),
                },
            )
            return True
        rain_30min = self.rain_windows()["30min"]
        if rain_30min <= self.number("preirrigation_rain_threshold_mm"):
            return False
        given = int(round(self._delivered_minutes))
        await self._set_lock(False)
        await self._log_event(
            event_type=f"{kind} Stopped By Rain",
            status="Stopped",
            target_mm=target_mm_for_log,
            deducted_mm=deducted_mm_for_log,
            runtime=given,
            notify_phone=True,
            message="stopped_by_rain",
            params={
                "cycle": self._cycle_name(kind),
                "given": given,
                "planned": runtime_for_log,
                "rain": units.depth_text(rain_30min, self.imperial),
            },
        )
        return True

    async def _stopped_by_wet_soil(
        self,
        *,
        kind: str,
        target_mm_for_log: float,
        deducted_mm_for_log: float,
        runtime_for_log: int,
    ) -> bool:
        """Before each later pulse of a routine watering, with When Soil Gets Wet
        During Watering set to stop and a readable probe: the soil already reads the wet threshold or
        more, so the rest is not given. The soak before this check is what lets
        the water reach the probe. The watering counts as done (the soil got
        what it needed), see run_routine_irrigation."""
        if self.store.state.soil_wet_action != SOIL_WET_STOP or not self.soil_moisture_entity:
            return False
        if self._manual_press:
            return False  # a press is the person's own decision to water: no automatic stop
        pct = self.soil_moisture_reading()  # None: no usable reading, so keep watering
        if pct is None or pct < self.number("soil_moisture_wet_pct"):
            return False
        given = int(round(self._delivered_minutes))
        await self._set_lock(False)
        await self._log_event(
            event_type=f"{kind} Stopped (Soil Wet)",
            status="Completed",
            target_mm=target_mm_for_log,
            deducted_mm=deducted_mm_for_log,
            runtime=given,
            notify_phone=True,
            message="stopped_soil_wet",
            params={
                "cycle": self._cycle_name(kind),
                "given": given,
                "planned": runtime_for_log,
                "pct": f"{pct:.0f}",
            },
        )
        return True

    async def _wait_for_pump_watts_or_abort(self, min_pump_watts: float, service: bool = False) -> None:
        """The pump-power wait, cut short by an abort, reload or shutdown --
        or, for a service run, the person switching it off."""
        pump = asyncio.ensure_future(self._wait_for_pump_watts(min_pump_watts))
        wakers = {asyncio.ensure_future(self._abort_or_paused(self._watering_cycle))}
        if service:
            wakers.add(asyncio.ensure_future(self._service_stop.wait()))
        try:
            await asyncio.wait({pump, *wakers}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            pump.cancel()
            for waker in wakers:
                waker.cancel()

    async def _wait_for_pump_watts(self, min_pump_watts: float) -> None:
        """Waits until the pump-power reading reaches min_pump_watts.

        Event-driven rather than a fixed 1s poll: a 1s poll can only ever
        notice a new reading once the sensor has actually reported one, so
        polling faster than the sensor updates bought nothing but wasted
        wakeups -- waiting on the entity's own state-changed event is
        exactly as responsive (reacts the instant a new reading arrives)
        without the busy-loop. The caller wraps this whole call in
        asyncio.wait_for(..., timeout=PUMP_POWER_WAIT_TIMEOUT_SECONDS), so
        cancellation on timeout still unwinds through the `finally` below
        and removes the listener -- the external 45s-cap-then-warn
        behavior is unchanged.
        """
        if await self._pump_watts() >= min_pump_watts:
            return

        watts_updated = asyncio.Event()

        @callback
        def _on_pump_power_change(event: Event) -> None:
            watts_updated.set()

        unsub = async_track_state_change_event(self.hass, [self.pump_power_entity], _on_pump_power_change)
        try:
            while await self._pump_watts() < min_pump_watts:
                watts_updated.clear()
                await watts_updated.wait()
        finally:
            unsub()

    def _track_schedule(self, sun_mode: str, offset_minutes: float, fixed_time: dt_time, action) -> Any:
        """Wire up one schedule trigger (deep soak or routine). Fixed clock
        time is the default and unchanged behavior; the four sun-relative
        modes fire once per day, offset from the local sunrise/sunset, and
        HA's sun helpers handle re-scheduling for the next day automatically
        -- same as async_track_time_change does for a fixed clock time."""
        if sun_mode == SUN_MODE_FIXED:
            return async_track_time_change(
                self.hass, action, hour=fixed_time.hour, minute=fixed_time.minute, second=fixed_time.second
            )
        offset = timedelta(minutes=offset_minutes)
        # async_track_sunrise/sunset call their action with no arguments,
        # unlike async_track_time_change (which passes `now`) -- adapt so
        # the same _on_deep_soak_time/_on_routine_time callbacks work either
        # way.
        @callback
        def sun_action() -> None:
            # A plain function would run in a worker thread, where hass.async_create_task is refused.
            action(None)

        if sun_mode == SUN_MODE_BEFORE_SUNRISE:
            return async_track_sunrise(self.hass, sun_action, offset=-offset)
        if sun_mode == SUN_MODE_AFTER_SUNRISE:
            return async_track_sunrise(self.hass, sun_action, offset=offset)
        if sun_mode == SUN_MODE_BEFORE_SUNSET:
            return async_track_sunset(self.hass, sun_action, offset=-offset)
        if sun_mode == SUN_MODE_AFTER_SUNSET:
            return async_track_sunset(self.hass, sun_action, offset=offset)
        # Unknown/corrupt value written by something else -- fail open to the
        # safe, always-correct fixed-time behavior rather than not scheduling
        # the zone at all.
        return async_track_time_change(
            self.hass, action, hour=fixed_time.hour, minute=fixed_time.minute, second=fixed_time.second
        )

    @callback
    def _on_deep_soak_time(self, now) -> None:
        self.hass.async_create_task(self.run_deep_soak())

    @callback
    def _on_routine_time(self, now) -> None:
        self.hass.async_create_task(self.run_routine_irrigation())

    # ------------------------------------------------------------------
    # Forecast gate: pre-emptively hold off a scheduled run when rain is
    # forecast, with a per-zone configurable dry-spell override so a wrong
    # or stuck forecast can never starve a plant indefinitely.
    # ------------------------------------------------------------------
    async def _get_forecast_precip_mm(self) -> tuple[float, float | None] | None:
        """Returns (precipitation_mm, probability_pct_or_None) for the next
        forecast period, or None if no usable forecast is available right
        now (entity missing/unavailable, service call failed, or the
        integration behind it returned nothing) -- callers must treat None
        as "can't tell, don't block on it"."""
        entity_id = self.weather_entity
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unavailable", "unknown"):
            return None
        try:
            response = await self.hass.services.async_call(
                "weather",
                "get_forecasts",
                {"entity_id": entity_id, "type": "daily"},
                blocking=True,
                return_response=True,
            )
        except Exception:  # noqa: BLE001 - a broken forecast must never block irrigation
            _LOGGER.exception("Forecast lookup failed for %s; failing open", entity_id)
            return None
        if not response:
            return None
        forecasts = (response.get(entity_id) or {}).get("forecast")
        if not forecasts:
            return None
        today = forecasts[0]
        precip = today.get("precipitation")
        if precip is None:
            return None
        prob = today.get("precipitation_probability")
        # Forecasts come in the weather entity's own unit -- inches on an HA
        # set to imperial. The thresholds are mm, so convert first.
        unit = state.attributes.get("precipitation_unit")
        precip_mm = float(precip) * PRECIP_UNIT_TO_MM.get(unit, 1.0)
        return precip_mm, (float(prob) if prob is not None else None)

    async def _forecast_gate_allows_run(self, cycle: str) -> bool:
        """`cycle` is "deep_soak" or "routine" -- they run on independent
        schedules so each gets its own skip streak. Returns True whenever
        the run should proceed (no weather entity configured, no rain
        forecast, forecast unreadable, or the dry-spell override just
        fired) and False only when a forecast-based skip should happen now."""
        count_attr = f"forecast_{cycle}_skip_count"
        start_attr = f"forecast_{cycle}_skip_start_ts"
        state = self.store.state

        if not self.weather_entity:
            return True

        forecast = await self._get_forecast_precip_mm()
        if forecast is None:
            # Fail open: an unreadable forecast is never grounds to skip,
            # and it doesn't count towards (or against) the dry streak.
            setattr(state, count_attr, 0)
            setattr(state, start_attr, None)
            return True

        precip_mm, prob_pct = forecast
        rain_forecast = precip_mm >= self.number("forecast_rain_threshold_mm") or (
            prob_pct is not None and prob_pct >= self.number("forecast_probability_threshold_pct") and precip_mm > 0
        )
        if not rain_forecast:
            setattr(state, count_attr, 0)
            setattr(state, start_attr, None)
            return True

        now_ts = dt_util.utcnow().timestamp()
        skip_start = getattr(state, start_attr)
        if skip_start is None:
            skip_start = now_ts
            setattr(state, start_attr, skip_start)

        override_days = self.number("forecast_dry_override_days")
        days_dry = (now_ts - skip_start) / 86400.0
        rain_since_skip_start = self.rain_since(skip_start)

        if days_dry >= override_days and rain_since_skip_start < max(self.number("rain_ignore_below_mm"), 1e-9):  # rain too small to count (1.8.3) does not keep the override off
            setattr(state, count_attr, 0)
            setattr(state, start_attr, None)
            await self.store.async_save()
            await self._log_event(
                event_type="Forecast Override",
                status="Override",
                target_mm=0.0,
                deducted_mm=0.0,
                runtime=0,
                notify_phone=True,
                message="forecast_override",
                params={"days": f"{days_dry:.1f}", "limit": f"{override_days:.0f}"},
            )
            return True

        setattr(state, count_attr, getattr(state, count_attr) + 1)
        self._journal_skip(cycle, precip_mm, now_ts)
        await self._decide(cycle, "skipped_forecast", rain_mm=round(precip_mm, 2))
        await self._log_event(
            event_type="Forecast Skip",
            status="Skipped",
            target_mm=0.0,
            deducted_mm=0.0,
            runtime=0,
            notify_phone=False,
            phone_title="",
            phone_msg="",
            extra_log=(
                f"Skipping {cycle} run: {units.depth_text(precip_mm, self.imperial)} rain forecast"
                + (f" ({prob_pct:.0f}% probability)" if prob_pct is not None else "")
                + f". Will override after {override_days:.0f} dry day(s) with no measured rain."
            ),
        )
        return False

    # ------------------------------------------------------------------
    # Skip journal: did skipping a watering for forecast rain pay off?
    # ------------------------------------------------------------------
    def _journal_skip(self, cycle: str, forecast_mm: float, now_ts: float) -> None:
        state = self.store.state
        state.forecast_skip_journal.append(
            {"ts": now_ts, "cycle": cycle, "forecast_mm": round(forecast_mm, 2), "actual_mm": None, "paid_off": None}
        )
        del state.forecast_skip_journal[: -calc.SKIP_JOURNAL_MAX_ENTRIES]

    def rain_between(self, start_ts: float, end_ts: float) -> float:
        """Rain (mm) between two times, from whatever rain sources the zone has."""
        state = self.store.state
        gauge = state.rain_tracker().sum_between_mm(start_ts, end_ts)
        source = self._wu()
        wu = source.sum_between(start_ts, end_ts) if source is not None else 0.0
        estimate = self._sensor_rain()
        if estimate is not None:
            wu = max(wu, estimate.sum_between_mm(start_ts, end_ts))
        if not state.manual_rain_samples:
            return max(gauge, wu)
        return max(gauge, wu, state.manual_rain_tracker().sum_between_mm(start_ts, end_ts))

    def judge_skip_journal(self) -> bool:
        """Fill in the entries that are 48 h old. True when something changed."""
        state = self.store.state
        now_ts = dt_util.utcnow().timestamp()
        has_rain_data = bool(self.rain_counter_entity) or state.manual_rain_used or self.uses_wu or self.rain_estimate_active
        threshold = self.number("forecast_rain_threshold_mm")
        changed = False
        for entry in state.forecast_skip_journal:
            if entry.get("judged"):
                continue
            end_ts = entry["ts"] + calc.SKIP_JUDGE_HOURS * 3600
            if end_ts > now_ts:
                continue
            entry["judged"] = True
            if has_rain_data:
                actual = self.rain_between(entry["ts"], end_ts)
                entry["actual_mm"] = round(actual, 2)
                entry["paid_off"] = calc.skip_paid_off(actual, entry["forecast_mm"], threshold)
            changed = True
        return changed

    def skip_hit_rate(self) -> tuple[int, int]:
        return calc.skip_hit_rate(self.store.state.forecast_skip_journal, dt_util.utcnow().timestamp())

    def _deep_soak_waits_for_routine(self, now_ts: float) -> bool:
        """True while a due deep soak should hold off for the next routine
        slot (see calc.deep_soak_waits_for_routine). A zone that has never
        run a routine has nothing to stretch around."""
        state = self.store.state
        if state.last_routine_ts is None:
            return False
        return calc.deep_soak_waits_for_routine(
            now_ts - state.last_routine_ts,
            now_ts - (state.last_deep_soak_ts or 0.0),
            self.number("deep_soak_interval_days"),
            self._routine_interval_days(),
            self._routine_buffer(),
            self._deep_buffer(),
        )

    def _stretch_deep_soak_ts(self, deep_ts: float) -> float:
        """The estimated deep soak time moved out to the routine's due time
        when the deep soak would wait for it."""
        state = self.store.state
        if state.last_routine_ts is None or state.last_deep_soak_ts is None:
            return deep_ts
        interval = self._routine_interval_days()
        routine_due_ts = state.last_routine_ts + interval * 86400 - self._routine_buffer()
        latest = (
            state.last_deep_soak_ts
            + self.number("deep_soak_interval_days") * 86400
            - self._deep_buffer()
            + interval * 86400
        )
        return max(deep_ts, min(routine_due_ts, latest))

    def _deep_soak_would_replace_routine(self, now_ts: float) -> bool:
        """True when a due routine should run as the deep soak instead: the
        deep soak is due and its own early gates (dry-down, wet fortnight,
        runtime caps) would let it run, so skipping the routine can't leave
        the zone unwatered."""
        state = self.store.state
        if not self.deep_soak_enabled or self.paused or state.last_deep_soak_ts is None:
            return False  # a zone that never soaked keeps its own soak slot
        if not calc.deep_soak_due(
            now_ts - (state.last_deep_soak_ts or 0.0),
            self.number("deep_soak_interval_days"),
            self._deep_buffer(),
        ):
            return False
        if not calc.drydown_satisfied(
            now_ts - (state.last_significant_rain_ts or 0.0), self.number("deep_soak_drydown_days")
        ):
            return False
        if self.rain_windows()["14d"] >= self.number("deep_soak_rain_threshold"):
            return False
        plan = calc.plan_deep_soak(
            self.deep_soak_target_mm(),
            self.number("flow_rate_mm_per_min"),
            pulse_count=max(int(round(self.number("deep_soak_pulse_count"))), 1),
            min_pulse_minutes=self._deep_min_pulse(),
            site=self.site,
        )
        if plan.total_runtime_minutes > self.number("deep_soak_max_runtime_minutes"):
            return False
        return state.today_runtime_minutes + plan.total_runtime_minutes <= self.number("max_daily_runtime_minutes")

    @_tracked_run
    async def run_deep_soak(self, *, replacing_routine: bool = False) -> None:
        """Port of avocado_deep_soak. Called by the 05:00 trigger and by the
        manual 'Run Deep Soak Now' button/service — same code, same gates.
        `replacing_routine` is set when a due routine hands over to it."""
        if not self.has_valve or not self.deep_soak_enabled:
            # Silent, like every other routine gate below -- a zone that has
            # deliberately turned this cycle off shouldn't get a log entry
            # every single day just for staying off. The manual "Run Deep
            # Soak Now" button/service hits this exact same gate, so it
            # no-ops too rather than bypassing the zone's own setting.
            return
        state = self.store.state
        now_ts = dt_util.utcnow().timestamp()
        if self.paused:
            return  # the Status sensor says so; nothing to log every day

        if state.lock_on:
            if self._service_active and calc.deep_soak_due(
                now_ts - (state.last_deep_soak_ts or 0.0),
                self.number("deep_soak_interval_days"),
                self._deep_buffer(),
            ):
                await self._log_skipped_for_service("Deep Soak")
            return
        if self._is_snoozed_today():
            return
        if not calc.deep_soak_due(
            now_ts - (state.last_deep_soak_ts or 0.0),
            self.number("deep_soak_interval_days"),
            self._deep_buffer(),
        ):
            return
        if not (replacing_routine or self._manual_press) and self._deep_soak_waits_for_routine(now_ts):
            return  # due, but a routine ran recently: wait for the next routine slot
        await self._refresh_wu_rain()
        if not calc.drydown_satisfied(
            now_ts - (state.last_significant_rain_ts or 0.0), self.number("deep_soak_drydown_days")
        ):
            await self._decide(
                "deep_soak",
                "skipped_drydown",
                until_ts=(state.last_significant_rain_ts or 0.0) + self.number("deep_soak_drydown_days") * 86400,
            )
            return
        rain_14d = self.rain_windows()["14d"]
        if rain_14d >= self.number("deep_soak_rain_threshold"):
            await self._decide("deep_soak", "skipped_wet_fortnight", rain_mm=round(rain_14d, 1))
            return
        if await self._weather_blocks("deep_soak"):
            return
        if not await self._forecast_gate_allows_run("deep_soak"):
            return

        deep_soak_pulse_count = max(int(round(self.number("deep_soak_pulse_count"))), 1)
        plan = calc.plan_deep_soak(
            self.deep_soak_target_mm(),
            self.number("flow_rate_mm_per_min"),
            pulse_count=deep_soak_pulse_count,
            min_pulse_minutes=self._deep_min_pulse(),
            site=self.site,
        )

        if plan.total_runtime_minutes > self.number("deep_soak_max_runtime_minutes"):
            await self._decide("deep_soak", "refused_deep_soak_cap", minutes=plan.total_runtime_minutes)
            await self._log_event(
                event_type="Deep Soak Cap Exceeded",
                status="ABORTED",
                target_mm=plan.target_mm,
                deducted_mm=0.0,
                runtime=plan.total_runtime_minutes,
                notify_phone=True,
                message="deep_soak_cap",
                params={"minutes": plan.total_runtime_minutes},
                level=LEVEL_WARNING,
            )
            return

        max_daily = self.number("max_daily_runtime_minutes")
        if state.today_runtime_minutes + plan.total_runtime_minutes > max_daily:
            await self._decide("deep_soak", "refused_daily_cap", cap=round(max_daily))
            await self._log_event(
                event_type="Max Daily Runtime Cap Reached",
                status="ABORTED",
                target_mm=plan.target_mm,
                deducted_mm=0.0,
                runtime=plan.total_runtime_minutes,
                notify_phone=True,
                message="daily_cap",
                params={
                    "cycle": self._cycle_name("Deep Soak"),
                    "used": f"{state.today_runtime_minutes:.0f}",
                    "minutes": plan.total_runtime_minutes,
                    "cap": f"{max_daily:.0f}",
                },
                level=LEVEL_WARNING,
            )
            return

        rain_30min = self.rain_windows()["30min"]
        if rain_30min > self.number("preirrigation_rain_threshold_mm"):
            await self._decide("deep_soak", "cancelled_rain", rain_mm=round(rain_30min, 1))
            await self._log_event(
                event_type="Pre-Irrigation Rain Cancellation",
                status="Cancelled",
                target_mm=plan.target_mm,
                deducted_mm=0.0,
                runtime=0,
                notify_phone=True,
                message="rain_cancel",
                params={"cycle": self._cycle_name("Deep Soak"), "rain": units.depth_text(rain_30min, self.imperial)},
            )
            return

        if state.lock_on or self._service_active or self.paused:
            # Something took the zone (or it was paused) while this cycle
            # was checking its gates.
            return
        await self._set_lock(True)
        await self._set_abort(False)

        run_started = dt_util.utcnow().timestamp()
        self._last_outcome = None  # never read an earlier run's outcome if this one does not start
        self._flow_target_l = self._flow_target_for(plan.target_mm)
        completed = await self._run_pulses(
            count=plan.pulse_count,
            pulse_minutes=plan.pulse_runtime_minutes,
            rest_minutes=int(round(self.number("deep_soak_pulse_rest_minutes"))),
            min_pump_watts=self.number("pump_min_watts"),
            kind="Deep Soak",
            target_mm_for_log=plan.target_mm,
            deducted_mm_for_log=0.0,
            runtime_for_log=plan.total_runtime_minutes,
        )

        if not completed or state.abort_on:
            await self._decide("deep_soak", "interrupted")
            return

        done_ts = dt_util.utcnow().timestamp()
        state.last_deep_soak_ts = done_ts
        # A deep soak also satisfies the routine watering: without this the
        # routine ran on its own clock and could add a full dose the very
        # next morning. Everything keyed on the last routine follows from
        # here -- the routine interval, the rain-credit window, the
        # next-run estimate and Days Until Next Run. Only a completed soak
        # counts (an aborted or interrupted one returned above).
        state.last_routine_ts = done_ts
        self._remember_run_length(run_started, deep=True)
        given_min, given_mm = self._given_amount(plan.total_runtime_minutes)
        state.today_runtime_minutes += given_min
        self._count_for_summary(given_min, "deep_soak", mm=given_mm)
        self._learn_flow_rate()
        self._record_decision("deep_soak", "done", minutes=round(given_min), amount_mm=round(given_mm, 1))
        await self.store.async_save()
        await self._end_wet_hold()  # the zone has just been watered
        await self._set_lock(False)
        next_ts, _ = self.routine_next_estimate()
        next_text = (
            self._msg(
                "notify.deep_soak_done_next.message",
                when=messages.when(self.hass, dt_util.as_local(dt_util.utc_from_timestamp(next_ts))),
            )
            if next_ts is not None
            else ""
        )
        await self._log_event(
            event_type="Deep Soak Completed",
            status="Completed",
            target_mm=plan.target_mm,
            deducted_mm=0.0,
            runtime=plan.total_runtime_minutes,
            notify_phone=True,
            message="deep_soak_done",
            params={
                "amount": units.depth_text(plan.target_mm, self.imperial),
                "pulses": plan.pulse_count,
                "minutes": plan.total_runtime_minutes,
                "next": next_text,
            },
            extra_log="Counts as routine watering: routine interval restarts from now.",
        )

    @_tracked_run
    async def run_routine_irrigation(self, manual: bool = False) -> None:
        """Port of avocado_routine_irrigation. Called by the 05:30 trigger and
        by the manual 'Run Routine Irrigation Now' button/service.

        `manual=True` marks this call as a human-triggered press (button or
        service, not the scheduled time trigger). A manual press waters
        even when the routine is not due (it skips the due, soil-wet,
        dry-down and forecast gates), then counts as the routine watering
        done. It still honours pause, snooze, the lock, frost, rain
        falling now and the runtime caps. Pressed before the schedule says
        so, it also feeds the self-tuning "early" signal (see
        _register_self_tune_signal / const.py's SELF_TUNE_* comment); a
        press that was already due, or blocked earlier by the lock/snooze
        gate, never touches the streak."""
        if not self.has_valve:
            return  # a climate-only zone has nothing to water with
        state = self.store.state
        now_ts = dt_util.utcnow().timestamp()
        last_run_ts = state.last_routine_ts or 0.0
        elapsed_seconds = now_ts - last_run_ts
        if self.paused:
            return  # the Status sensor says so; nothing to log every day

        if state.lock_on:
            if self._service_active and calc.routine_due(
                elapsed_seconds,
                self._routine_interval_days(),
                self._routine_buffer(),
            ):
                await self._log_skipped_for_service("Routine Irrigation")
            return
        if self._is_snoozed_today():
            return
        await self._check_deficit_end()

        # effective_avg_peak_temp() (not avg_peak_temp()) drives this: real
        # recorded days when there are any, otherwise the Fallback / Manual
        # Temperature slider -- see watering_temp.
        interval_days = self._routine_interval_days()
        interval_due = calc.routine_due(elapsed_seconds, interval_days, self._routine_buffer())

        # A due deep soak replaces this routine instead of adding a second
        # watering on top of it.
        if interval_due and not manual and self._deep_soak_would_replace_routine(now_ts):
            await self.run_deep_soak(replacing_routine=True)
            return

        # Soil moisture (if configured and currently readable) becomes the
        # direct decider at the extremes, ahead of the plain time-interval
        # estimate -- see calc.routine_due_with_soil_moisture's docstring.
        # Deliberately routine-only, not deep soak (see const.py's
        # CONF_SOIL_MOISTURE_ENTITY comment).
        moisture_pct = await self._soil_moisture_pct()
        # A manual press is the person's own decision to water now: it skips
        # the "is it due / is the soil wet / dry-down / forecast" gates, and
        # still honours pause, the lock, snooze, frost, the runtime caps and
        # rain falling right now.
        if not manual and not calc.routine_due_with_soil_moisture(
            interval_due,
            moisture_pct,
            self.number("soil_moisture_dry_pct"),
            self.number("soil_moisture_wet_pct"),
        ):
            # This is the plain time-based model's own "not yet due" verdict
            # (soil moisture, if configured, didn't override it to True) --
            # a manual press landing here, itself, is the self-tune "early"
            # signal, independent of whether anything actually gets watered.
            if interval_due:
                # Due by the schedule, but the soil is wet: say so, instead
                # of skipping silently.
                await self._note_wet_hold(now_ts, interval_days, moisture_pct)
                await self._decide("routine", "skipped_soil_wet", pct=round(moisture_pct))
                await self._log_event(
                    event_type="Routine Skipped (Soil Wet)",
                    status="Skipped",
                    target_mm=0.0,
                    deducted_mm=0.0,
                    runtime=0,
                    notify_phone=False,
                    phone_title="",
                    phone_msg="",
                    extra_log=f"Soil moisture {moisture_pct:.0f}% is at or above the wet threshold.",
                )
            else:
                await self._end_wet_hold_if_not_wet(moisture_pct)
            return
        await self._end_wet_hold_if_not_wet(moisture_pct)
        await self._note_frozen_wet_probe()
        await self._refresh_wu_rain()
        if not manual and not calc.drydown_satisfied(
            now_ts - (state.last_significant_rain_ts or 0.0), self.number("routine_drydown_days")
        ):
            await self._decide(
                "routine",
                "skipped_drydown",
                until_ts=(state.last_significant_rain_ts or 0.0) + self.number("routine_drydown_days") * 86400,
            )
            return
        if await self._weather_blocks("routine"):
            return
        if not manual and not await self._forecast_gate_allows_run("routine"):
            return

        deficit_share, deficit_reason = self.deficit()  # for the log's notes; the dose scales in _routine_plan
        # Brought forward by a dry probe (the schedule says not yet): only the
        # elapsed days' share of the dose, so a probe stuck on "dry" can't
        # flood the zone with a full dose every morning.
        interval_fraction = 1.0 if interval_due else calc.early_run_fraction(elapsed_seconds, interval_days)
        # The same plan the rain check and the Status estimate use (_routine_plan).
        plan = self._routine_plan(interval_fraction=interval_fraction)

        # Only a zone that HAS watered before can be overdue -- a brand-new
        # one would otherwise measure its gap from 1970 (~20,000 days).
        # (A pause is deliberate: the gap only counts from when it ended.)
        overdue_days = int((now_ts - max(last_run_ts, state.pause_ended_ts or 0.0)) / 86400)
        if state.last_routine_ts is not None and overdue_days > max(10, int(interval_days * 2.5)):
            await self._log_event(
                event_type="Irrigation Overdue",
                status="WARNING",
                target_mm=0.0,
                deducted_mm=0.0,
                runtime=0,
                notify_phone=True,
                message="overdue",
                params={"days": overdue_days},
                level=LEVEL_WARNING,
            )

        max_runtime = self.number("max_runtime_minutes")
        if plan.calc_runtime_minutes > max_runtime:
            await self._decide("routine", "refused_runtime_cap", minutes=plan.calc_runtime_minutes, cap=round(max_runtime))
            await self._log_event(
                event_type="Runtime Cap Exceeded",
                status="ABORTED",
                target_mm=round(plan.interval_target_mm, 1),
                deducted_mm=round(plan.eff_rain_mm, 1),
                runtime=plan.calc_runtime_minutes,
                notify_phone=True,
                message="routine_cap",
                params={"minutes": plan.calc_runtime_minutes, "cap": f"{max_runtime:.0f}"},
                level=LEVEL_WARNING,
            )
            return

        max_daily = self.number("max_daily_runtime_minutes")
        if state.today_runtime_minutes + plan.calc_runtime_minutes > max_daily:
            await self._decide("routine", "refused_daily_cap", cap=round(max_daily))
            await self._log_event(
                event_type="Max Daily Runtime Cap Reached",
                status="ABORTED",
                target_mm=round(plan.interval_target_mm, 1),
                deducted_mm=round(plan.eff_rain_mm, 1),
                runtime=plan.calc_runtime_minutes,
                notify_phone=True,
                message="daily_cap",
                params={
                    "cycle": self._cycle_name("Routine Irrigation"),
                    "used": f"{state.today_runtime_minutes:.0f}",
                    "minutes": plan.calc_runtime_minutes,
                    "cap": f"{max_daily:.0f}",
                },
                level=LEVEL_WARNING,
            )
            return

        if plan.calc_runtime_minutes <= 0:
            await self._decide(
                "routine",
                # No rain behind it: the water needed is simply less than a minute of watering (cold
                # weather, low demand), which must not be blamed on rain that did not fall (1.8.3).
                "skipped_rain_credit" if plan.eff_rain_mm > 0.0 else "skipped_no_demand",
                rain_mm=round(plan.eff_rain_mm, 1),
                target_mm=round(plan.interval_target_mm, 1),
            )
            await self._log_event(
                event_type="Rain Credit Sufficient",
                status="Skipped",
                target_mm=round(plan.interval_target_mm, 1),
                deducted_mm=round(plan.eff_rain_mm, 1),
                runtime=0,
            )
            return

        rain_30min = self.rain_windows()["30min"]
        if rain_30min > self.number("preirrigation_rain_threshold_mm"):
            await self._decide("routine", "cancelled_rain", rain_mm=round(rain_30min, 1))
            await self._log_event(
                event_type="Pre-Irrigation Rain Cancellation",
                status="Cancelled",
                target_mm=round(plan.interval_target_mm, 1),
                deducted_mm=round(plan.eff_rain_mm, 1),
                runtime=0,
                notify_phone=True,
                message="rain_cancel",
                params={
                    "cycle": self._cycle_name("Routine Irrigation"),
                    "rain": units.depth_text(rain_30min, self.imperial),
                },
            )
            return

        if state.lock_on or self._service_active or self.paused:
            # Something took the zone (or it was paused) while this cycle
            # was checking its gates.
            return
        await self._set_lock(True)
        await self._set_abort(False)
        await self._end_wet_hold()  # watering is actually starting
        if manual and not interval_due:
            # Pressed before the schedule says so, and the run goes ahead: the
            # self-tune "early" signal.
            await self._register_self_tune_signal("early")

        run_started = dt_util.utcnow().timestamp()
        self._last_outcome = None  # never read an earlier run's outcome if this one does not start
        self._flow_target_l = self._flow_target_for(plan.needed_mm)
        completed = await self._run_pulses(
            count=plan.pulse_count,
            pulse_minutes=plan.pulse_runtime_minutes,
            rest_minutes=int(round(self.number("routine_pulse_rest_minutes"))),
            min_pump_watts=self.number("pump_min_watts"),
            kind="Routine Irrigation",
            target_mm_for_log=round(plan.interval_target_mm, 1),
            deducted_mm_for_log=round(plan.eff_rain_mm, 1),
            runtime_for_log=plan.calc_runtime_minutes,
        )

        if self._last_outcome == _SOIL and not state.abort_on:
            # Stopped between pulses because the soil is wet: the soil got what it needed,
            # so this is the watering (the valve minutes already count toward the daily cap).
            given = self._delivered_minutes
            state.last_routine_ts = dt_util.utcnow().timestamp()
            self._remember_run_length(run_started, deep=False)
            given, given_mm = self._given_amount(given)
            self._count_for_summary(given, "routine", mm=given_mm)
            self._record_decision("routine", "done", minutes=round(given), amount_mm=round(given_mm, 1))
            await self.store.async_save()
            return
        if not completed or state.abort_on:
            await self._decide("routine", "interrupted")
            return

        state.last_routine_ts = dt_util.utcnow().timestamp()
        self._remember_run_length(run_started, deep=False)
        given_min, given_mm = self._given_amount(plan.calc_runtime_minutes)
        state.today_runtime_minutes += given_min
        self._count_for_summary(given_min, "routine", mm=given_mm)
        self._learn_flow_rate()
        self._record_decision("routine", "done", minutes=round(given_min), amount_mm=round(given_mm, 1))
        await self.store.async_save()
        await self._set_lock(False)
        await self._log_event(
            event_type="Routine Irrigation Completed",
            status="Completed",
            target_mm=round(plan.interval_target_mm, 1),
            deducted_mm=round(plan.eff_rain_mm, 1),
            runtime=plan.calc_runtime_minutes,
            notify_phone=True,
            message="routine_done",
            params={
                "minutes": plan.calc_runtime_minutes,
                "target": units.depth_text(plan.interval_target_mm, self.imperial),
                "rain": units.depth_text(plan.eff_rain_mm, self.imperial),
                "notes": self._routine_notes(interval_due, moisture_pct, deficit_share, deficit_reason),
            },
        )

    async def _note_wet_hold(self, now_ts: float, interval_days: int, moisture_pct: float) -> None:
        """A due run skipped for wet soil. Soil can stay wet for days after
        heavy rain, so this never overrides the probe -- but once wet
        readings have held watering back for SOIL_WET_HOLD_ALERT_INTERVALS
        routine intervals, send one alert to check it (a probe sitting in a
        puddle, or reading wrong)."""
        state = self.store.state
        if state.wet_hold_since_ts is None:
            state.wet_hold_since_ts = now_ts
            state.wet_hold_alerted = False
            await self.store.async_save()
            return
        held_days = (now_ts - state.wet_hold_since_ts) / 86400
        if state.wet_hold_alerted or held_days < SOIL_WET_HOLD_ALERT_INTERVALS * interval_days:
            return
        state.wet_hold_alerted = True
        await self.store.async_save()
        await self._log_event(
            event_type="Soil Probe Check",
            status="Warning",
            target_mm=0.0,
            deducted_mm=0.0,
            runtime=0,
            notify_phone=True,
            message="probe_check",
            params={"pct": f"{moisture_pct:.0f}", "days": f"{held_days:.0f}"},
            level=LEVEL_WARNING,
            extra_log=f"Wet-soil hold for {held_days:.1f} days (routine interval {interval_days} days).",
        )

    async def _end_wet_hold_if_not_wet(self, moisture_pct: float | None) -> None:
        """A fresh reading that isn't wet ends a wet hold. (An unusable
        reading doesn't: the hold also ends when a routine run starts.)"""
        state = self.store.state
        if state.wet_hold_since_ts is None or moisture_pct is None:
            return
        if moisture_pct >= self.number("soil_moisture_wet_pct"):
            return
        await self._end_wet_hold()

    async def _end_wet_hold(self) -> None:
        state = self.store.state
        if state.wet_hold_since_ts is None:
            return
        state.wet_hold_since_ts = None
        state.wet_hold_alerted = False
        state.wet_hold_frozen_alerted = False
        await self.store.async_save()

    async def _note_frozen_wet_probe(self) -> None:
        """The wet hold reached its limit on a probe that hasn't reported for
        24 h: its (wet) reading is now ignored and the schedule decides.
        Say so once per hold."""
        state = self.store.state
        if state.wet_hold_frozen_alerted or not self._wet_hold_at_limit():
            return
        raw = self.soil_moisture_raw()
        if self.soil_moisture_check()[1] != "stale" or raw is None or raw < self.number("soil_moisture_wet_pct"):
            return
        held_days = self._wet_hold_days() or 0.0
        state.wet_hold_frozen_alerted = True
        await self.store.async_save()
        await self._log_event(
            event_type="Soil Probe Check",
            status="Warning",
            target_mm=0.0,
            deducted_mm=0.0,
            runtime=0,
            notify_phone=True,
            message="probe_frozen",
            params={"pct": f"{raw:.0f}", "days": f"{held_days:.0f}"},
            level=LEVEL_WARNING,
            extra_log=f"Wet-soil hold at {held_days:.1f} days, probe not reporting: schedule decides.",
        )

    def _routine_notes(
        self, interval_due: bool, moisture_pct: float | None, deficit_share: float, deficit_reason: str
    ) -> str:
        """What moisture and deficit mode did to this run, for the message."""
        notes = []
        if not interval_due and moisture_pct is not None:
            notes.append(self._msg("notes.soil_dry_forced", pct=f"{moisture_pct:.0f}"))
        if deficit_reason == "active":
            notes.append(self._msg("notes.deficit_active", pct=f"{deficit_share * 100:.0f}"))
        else:
            key = {
                "full_dose_hot": "deficit_hot",
                "full_dose_soil_dry": "deficit_soil_dry",
                "full_dose_no_temp": "deficit_no_temp",
                "full_dose_young_plant": "deficit_young",
            }.get(deficit_reason)
            if key:
                notes.append(self._msg(f"notes.{key}"))
        return "".join(notes)

    @_tracked_run
    async def test_pulse(self, seconds: int) -> None:
        """Bench-test helper: one short valve pulse bypassing every schedule/
        dry-down/rain gate, so the physical valve + pump-power audit path can
        be verified before the real schedule runs unattended. Still goes
        through the mutex lock and the same watchdogs as a real cycle."""
        self._refuse_without_valve()
        if self.store.state.lock_on or self._service_active:
            _LOGGER.warning("ZoneFlow: test pulse skipped, lock already held")
            return
        await self._set_lock(True)
        await self._set_abort(False)
        completed = await self._run_pulses(
            count=1,
            pulse_minutes=max(seconds / 60, 1 / 60),
            rest_minutes=0,
            min_pump_watts=self.number("pump_min_watts"),
            kind="Test Pulse",
            target_mm_for_log=0.0,
            deducted_mm_for_log=0.0,
            runtime_for_log=0,
        )
        if not completed:
            return  # aborted, stopped or failed -- already handled and logged
        await self._set_lock(False)
        await self._log_event(
            event_type="Manual Test Pulse",
            status="Completed",
            target_mm=0.0,
            deducted_mm=0.0,
            runtime=0,
            notify_phone=False,
            phone_title="",
            phone_msg="",
        )

    # ------------------------------------------------------------------
    # Service / check runs
    # ------------------------------------------------------------------
    @property
    def service_active(self) -> bool:
        return self._service_active

    def add_service_listener(self, listener) -> Any:
        """Called when a service run starts or ends (the Service Mode
        switch shows it). Returns the remover."""
        self._service_listeners.append(listener)
        return lambda: self._service_listeners.remove(listener)

    def _notify_service_listeners(self) -> None:
        for listener in list(self._service_listeners):
            listener()
        self._notify_status()

    async def water_now(self, minutes: float) -> None:
        """Water for `minutes` by hand ("Water now" with a duration). Within
        the safety limits: not while paused, no longer than the routine cap,
        and inside the day's runtime cap. It counts as watering in the water
        record (litres, last watering amount) but does not move the routine
        or deep soak schedule."""
        self._refuse_without_valve()
        self._refuse_if_paused()
        minutes = float(minutes)
        cap = self.number("max_runtime_minutes")
        if minutes < 1 or minutes > cap:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="water_now_out_of_range",
                translation_placeholders={"max": f"{cap:.0f}"},
            )
        await self.start_service_run(minutes, counted=True, split=True)

    async def start_service_run(
        self,
        minutes: float,
        *,
        from_switch: bool = False,
        measure_area: float | None = None,
        counted: bool = False,
        split: bool = False,
    ) -> None:
        """Run the valve for `minutes` to check emitters, flush a line or
        find a leak -- the 1/5/10 min buttons and the Service Mode switch.

        Never counted as watering: it doesn't set Last Routine / Last Deep
        Soak, move the schedule or feed self-tuning. It does take the zone
        lock and the shared pump and run the same pump audit, watchdogs and
        confirmed valve close as a real cycle, and its minutes count toward
        the daily runtime safety cap. Refused (with a message) while the
        zone or its shared pump is busy, or when the daily cap has no room
        left; a run longer than the room left is shortened to fit.

        Returns once the run has started; the run itself carries on in the
        background so a button press or switch doesn't hang."""
        self._refuse_without_valve()
        state = self.store.state
        if self._stopping:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="zone_busy")
        # _runs: a cycle may still be checking its gates before it takes the
        # lock -- it must not end up running alongside a service run.
        if self._service_active or state.lock_on or self._runs:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="zone_busy")
        pump_lock = self._get_pump_lock()
        if pump_lock.locked() or getattr(pump_lock, "_waiters", None):
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="pump_busy")
        room = self.number("max_daily_runtime_minutes") - state.today_runtime_minutes
        if room < 1:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="daily_cap_reached")
        shortened = float(minutes) > room
        minutes = min(float(minutes), room)
        pulses = self._manual_pulses(minutes) if split else None
        self._service_active = True
        self._service_counted = counted
        self._service_stop.clear()
        self._notify_service_listeners()
        self.hass.async_create_task(self._service_task(minutes, from_switch, shortened, measure_area, counted, pulses))

    def _manual_pulses(self, minutes: float) -> tuple[int, float, int]:
        """A typed "Water now" in pulses, the way the zone's own routine
        watering splits: the zone's Routine Pulse Count, more of them where the
        soil or slope needs it to take the water without runoff, and the zone's
        soak between them. Returns (pulses, minutes per pulse, soak minutes)."""
        count = calc.soil_pulse_count(
            minutes * self.number("flow_rate_mm_per_min"),
            *self.site,
            minimum=max(int(round(self.number("routine_pulse_count"))), 1),
        )
        count, each = calc.split_pulses(minutes, count, self._routine_min_pulse())
        if count * each > minutes + 1e-9:
            # A typed time shorter than one minimum pulse: exactly what was typed, never longer.
            count, each = 1, float(minutes)
        return count, each, int(round(self.number("routine_pulse_rest_minutes")))

    async def _service_task(
        self, minutes: float, from_switch: bool, shortened: bool, measure_area: float | None = None,
        counted: bool = False, pulses: tuple[int, float, int] | None = None,
    ) -> None:
        """Owns the service-run flags, so they're cleared however the run
        ends -- including a zone that started stopping before it began."""
        self._measuring = measure_area is not None
        try:
            await self._service_run(minutes, from_switch, shortened, measure_area, counted, pulses)
        finally:
            self._measuring = False
            self._service_counted = False
            self._service_active = False
            self._service_stop.clear()
            self._notify_service_listeners()

    async def stop_service_run(self) -> None:
        """The Service Mode switch turned off: end the service run now."""
        if self._service_active:
            self._service_stop.set()

    @_tracked_run
    async def _service_run(
        self, minutes: float, from_switch: bool, shortened: bool, measure_area: float | None = None,
        counted: bool = False, pulses: tuple[int, float, int] | None = None,
    ) -> None:
        state = self.store.state
        if state.lock_on:
            return
        await self._set_lock(True)
        await self._set_abort(False)
        self._last_outcome = None
        count, pulse_minutes, rest_minutes = pulses or (1, minutes, 0)
        completed = await self._run_pulses(
            count=count,
            pulse_minutes=pulse_minutes,
            rest_minutes=rest_minutes,
            min_pump_watts=self.number("pump_min_watts"),
            kind=SERVICE_RUN_KIND,
            target_mm_for_log=0.0,
            deducted_mm_for_log=0.0,
            runtime_for_log=int(round(minutes)),
        )
        stopped_by_person = self._last_outcome == _USER_STOPPED
        if not completed and not stopped_by_person:
            if measure_area is not None:
                await self._log_flow_measurement("Failed", "flow_measure_failed", minutes=self._open_seconds / 60)
            return  # aborted, interrupted or failed -- already handled and logged
        if completed:
            # A finished pulse isn't counted by the pulse loop (a watering
            # cycle adds its planned minutes itself); a stopped one was.
            state.today_runtime_minutes += count * pulse_minutes
        await self.store.async_save()
        await self._set_lock(False)
        ran = self._delivered_minutes
        auto_off = completed and from_switch
        cap_note = " (shortened to fit today's runtime safety cap)" if shortened else ""
        if counted and (completed or ran > 0):
            # "Water now": the water went on, so the record shows it.
            self._count_for_summary(ran, "manual")
            await self.store.async_save()
        await self._log_event(
            event_type="Manual Watering" if counted else SERVICE_RUN_KIND,
            status="Auto-Off" if auto_off else ("Completed" if completed else "Stopped"),
            target_mm=0.0,
            deducted_mm=0.0,
            runtime=int(round(ran)),
            notify_phone=auto_off,
            message="service_auto_off_capped" if shortened else "service_auto_off",
            params={"minutes": f"{ran:.0f}"},
            level=LEVEL_WARNING,
            extra_log=(
                f"Manual watering: {ran:.1f} min, counted in the water record{cap_note}."
                if counted else f"Service run: {ran:.1f} min, not counted as watering{cap_note}."
            ),
        )
        if measure_area is not None:
            await self._finish_flow_measurement(measure_area, minutes, stopped_by_person)

    def valve_open_times(self) -> dict[str, Any] | None:
        """The longest the valve is open in one go, from the zone's own settings
        as they are now (None for a zone with no valve): what the valve's own
        auto-off timer has to allow, or it cuts a run short. Counts the routine
        watering (the biggest dose its tiers and days between waterings can give,
        split the way the zone splits it), the deep soak, and the service and
        test runs. A typed "Water now" is the person's own choice and is given
        apart (the `with_water_now` values)."""
        if not self.has_valve:
            return None
        flow = self.number("flow_rate_mm_per_min")
        gaps = self._routine_interval_settings()
        normal_gap, hot_gap = gaps["normal_interval_days"], gaps["hot_interval_days"]
        routine_cap = self.number("max_runtime_minutes")
        routine_total = calc.largest_routine_minutes(
            flow_rate=flow,
            runtime_cap=routine_cap,
            weekly_mm=(
                self.number("target_weekly_mm"),
                self.number("target_weekly_hot_mm"),
                self.number("target_weekly_cool_mm"),
            ),
            interval_days=(normal_gap, hot_gap, normal_gap),
            scale=self.mulch_factor(),
            demand_model_et=self.demand_model in (DEMAND_MODEL_ET, DEMAND_MODEL_FAO56),
        )
        routine_count = max(int(round(self.number("routine_pulse_count"))), 1)
        routine = calc.longest_pulse_minutes(routine_total, flow, routine_count, self._routine_min_pulse(), self.site)
        flow_mode = self.flow_delivery_problem() is None  # a pulse may run up to its limit (1.8)
        if flow_mode:
            routine = self._flow_pulse_limit_minutes("Routine Irrigation", routine, routine_count)
        deep = 0.0
        if self.deep_soak_enabled and flow > 0:
            plan = calc.plan_deep_soak(
                self.number("deep_soak_target_mm"),  # not the root-zone cap: the longest the settings allow
                flow,
                pulse_count=max(int(round(self.number("deep_soak_pulse_count"))), 1),
                min_pulse_minutes=self._deep_min_pulse(),
                site=self.site,
            )
            # A deep soak over its own cap is refused, so it never runs.
            if plan.total_runtime_minutes <= self.number("deep_soak_max_runtime_minutes"):
                deep = plan.pulse_runtime_minutes
                if flow_mode:
                    deep = self._flow_pulse_limit_minutes("Deep Soak", deep, plan.pulse_count)
        service = max(
            self.number("service_mode_auto_off_minutes"),
            float(max(SERVICE_RUN_BUTTON_MINUTES)),
            float(FLOW_MEASURE_MINUTES),
        )
        longest = max(routine, deep, service)
        # The valve is open a little before the pulse is timed: while the pump-power check waits
        # for the pump to come up (up to PUMP_POWER_WAIT_TIMEOUT_SECONDS), and for the Valve Overlap
        # seconds the next zone's hand-over keeps it open after its pulse.
        extra = (PUMP_POWER_WAIT_TIMEOUT_SECONDS if self.pump_power_entity else 0) + self.number("valve_overlap_seconds")
        by_hand = max(
            longest,
            calc.longest_pulse_minutes(routine_cap, flow, routine_count, self._routine_min_pulse(), self.site),
        )
        return {
            "longest_minutes": round(longest, 1),
            "recommended_timer_minutes": calc.recommended_backup_timer_minutes(longest + extra / 60.0),
            "open_before_and_after_minutes": round(extra / 60.0, 2),
            "routine_minutes": round(routine, 1),
            "deep_soak_minutes": round(deep, 1),
            "service_minutes": round(service, 1),
            "with_water_now_minutes": round(by_hand, 1),
            "recommended_timer_with_water_now_minutes": calc.recommended_backup_timer_minutes(by_hand + extra / 60.0),
            "my_timer_minutes": round(self.number("valve_timer_minutes"), 1),
        }

    async def start_flow_measurement(self, area_m2: float) -> None:
        """Measure the emitter flow rate with the flow meter: a service run
        of FLOW_MEASURE_MINUTES, then litres / area / minutes. Refused (like
        any service run) while the zone or its pump is busy."""
        await self.start_service_run(FLOW_MEASURE_MINUTES, measure_area=area_m2)

    async def _finish_flow_measurement(self, area_m2: float, planned: float, stopped_by_person: bool) -> None:
        minutes = self._open_seconds / 60  # how long the valve was really open
        if stopped_by_person:
            await self._log_flow_measurement("Cancelled", None, minutes=minutes)
            return
        liters = self._run_liters
        lo, hi = NUMBER_DEFS["flow_rate_mm_per_min"][1:3]
        long_enough = minutes >= min(FLOW_MEASURE_MIN_MINUTES, 0.8 * planned) and minutes >= 1
        rate = liters / area_m2 / minutes if liters and long_enough else None
        number = self.numbers.get("flow_rate_mm_per_min")
        if rate is None or not lo <= rate <= hi or number is None:
            await self._log_flow_measurement("Failed", "flow_measure_failed", minutes=minutes, liters=liters)
            return
        await number.async_set_metric_value(round(rate, 3))
        if (area := self.numbers.get("zone_area_m2")) is not None and 0 < area_m2 <= NUMBER_DEFS["zone_area_m2"][2]:
            await area.async_set_metric_value(round(area_m2, 2))  # 1.8: the zone's area, for watering by the meter
        shown = units.to_display("flow_rate_mm_per_min", rate, self.imperial)
        await self._log_flow_measurement(
            "Completed",
            "flow_measured",
            minutes=minutes,
            liters=liters,
            rate=f"{shown:.2f} {'in/h' if self.imperial else 'mm/min'}",
            extra=f"Flow rate measured: {rate:.3f} mm/min ({liters:.1f} L over {area_m2:.2f} m2 in {minutes:.1f} min).",
        )

    async def _log_flow_measurement(
        self,
        status: str,
        message: str | None,
        *,
        minutes: float,
        liters: float | None = None,
        rate: str = "",
        extra: str | None = None,
    ) -> None:
        """The measurement's result was asked for: it goes to the phone
        whatever the Notifications setting -- or, with no notify target, to
        Home Assistant's notifications."""
        params = {"volume": units.volume_text(liters or 0.0, self.imperial), "minutes": f"{minutes:.0f}", "rate": rate}
        await self._log_event(
            event_type="Flow Rate Measurement",
            status=status,
            target_mm=0.0,
            deducted_mm=0.0,
            runtime=int(round(minutes)),
            notify_phone=message is not None,
            message="flow_measured" if message == "flow_measured" else "flow_measure_failed",
            params=params,
            level=LEVEL_WARNING if status == "Failed" else LEVEL_INFO,
            always_notify=True,
            extra_log=extra,
        )
        if message is not None and not self.notify_entity:
            persistent_notification.async_create(
                self.hass,
                self._msg(f"notify.{message}.message", **params),
                title=f"{self.entry.title}: {self._msg(f'notify.{message}.title', **params)}",
                notification_id=f"{DOMAIN}_{self.entry.entry_id}_flow_measurement",
            )

    async def _log_skipped_for_service(self, kind: str) -> None:
        """A scheduled cycle found a service run holding the zone: say so
        (it runs at its next scheduled time instead)."""
        await self._decide(_CYCLE_KEYS.get(kind, "routine"), "skipped_service")
        await self._log_event(
            event_type=f"{kind} Skipped (Service Run)",
            status="Skipped",
            target_mm=0.0,
            deducted_mm=0.0,
            runtime=0,
            notify_phone=False,
            phone_title="",
            phone_msg="",
        )

    async def reset_lock(self) -> None:
        """Manual emergency reset (button/service), not time-gated. Also
        stops a run that is going (service run, scheduled run, deep soak, test pulse), so the
        valve doesn't keep running unlocked."""
        if self._service_active:
            self._service_stop.set()
        if self._runs:
            # A scheduled run, a deep soak or a test pulse is going: stop it first (it closes its
            # valve and ends), so the valve is never left running with the lock cleared (1.8.3).
            await self._set_abort(True)
        for _ in range(int(CYCLE_STOP_TIMEOUT_SECONDS / 0.25)):
            if not (self._runs or self._service_active):
                break
            await asyncio.sleep(0.25)
        await self.greenhouse.async_reset_mist_halt()  # a halted mister too
        await self._set_lock(False)
        await self._set_abort(False)
        self.store.state.high_flow_latch = False
        await self.store.async_save()  # a restart right after must not bring the latch back
        if (master := self._master()) is not None:
            await master.async_reset()  # a master valve closed for safety may open again
        await self._log_event(
            event_type="Manual Lock Reset",
            status="WARNING",
            target_mm=0.0,
            deducted_mm=0.0,
            runtime=0,
            notify_phone=False,
            phone_title="",
            phone_msg="",
        )

    def _is_snoozed_today(self) -> bool:
        """See run_deep_soak()/run_routine_irrigation()'s snooze gate and
        state_store.py's snooze_date_iso comment. A plain local-date string
        comparison rather than a timestamp/duration -- it self-expires the
        moment the calendar date changes, with no separate cleanup needed,
        and it means "skip today" always means today's local calendar day
        regardless of what time the button was pressed."""
        today = dt_util.now().date().isoformat()
        if self.store.state.snooze_date_iso == today:
            return True
        parent = self.parent_controller
        if parent is not None and parent is not self and parent.store.state.snooze_date_iso == today:
            return True  # its greenhouse is snoozed
        area = self.area
        return area is not None and area.snoozed_today

    async def snooze_today(self) -> None:
        """Manual 'Snooze Today' button/service. Skips whichever of this
        zone's scheduled cycles (deep soak, routine, or both) hasn't
        already run today, without touching any other setting -- the
        zone's schedule, targets, and every other gate go right back to
        normal starting tomorrow with no further action needed. Does
        nothing to an already-running cycle (the mutex lock, not this
        flag, governs that) -- it only prevents a NEW cycle from starting
        for the rest of today."""
        self.store.state.snooze_date_iso = dt_util.now().date().isoformat()
        await self.store.async_save()
        self._notify_status()
        for crop in self.crops:
            crop._notify_status()  # a greenhouse's Snooze Today is its crops' too
        await self._register_self_tune_signal("skip")
        await self._log_event(
            event_type="Manual Snooze Today",
            status="INFO",
            target_mm=0.0,
            deducted_mm=0.0,
            runtime=0,
            notify_phone=False,
            phone_title="",
            phone_msg="",
        )

    def _chain_marks(self) -> list[tuple[float, float]]:
        """The doses rain took since the last real watering, oldest first (1.7.7: the
        rain credit rolls). Empty for a zone with no such marks, one that was watered
        since, or one whose marks were written before 1.7.7 (it keeps the old way)."""
        state = self.store.state
        self._adopt_legacy_mark()
        if state.rain_window_base_ts is None:
            return []
        marks = []
        for item in state.rain_credit_marks or []:
            try:
                marks.append((float(item[0]), float(item[1])))
            except (TypeError, ValueError, IndexError):
                continue
        # The chain is only as long as the last watering is its own latest mark: a real watering
        # after it, or a Last Routine time set back before it, starts the credit over.
        # A mark dated in the future (the clock was stepped back) cannot be placed: no chain.
        if not marks or abs((state.last_routine_ts or 0.0) - marks[-1][0]) > 1 or marks[-1][0] > dt_util.utcnow().timestamp() + 60:
            return []
        return marks

    def _adopt_legacy_mark(self) -> None:
        """A zone saved by 1.7.6 carries its rain mark as `rain_credit_spent_*` only. While that
        mark is still inside the window, turn it into a rolling-credit chain so the days of rain
        before it count again at once. 1.7.6 never saved the watering before the mark, so the
        window is taken to start one interval before the mark (the credit reaches back no
        further than one interval anyway)."""
        state = self.store.state
        spent_ts = state.rain_credit_spent_ts
        if state.rain_window_base_ts is not None or state.rain_credit_marks or not spent_ts or state.rain_credit_spent_mm <= 0:
            return
        now_ts = dt_util.utcnow().timestamp()
        interval = self._routine_interval_days() * 86400
        if abs((state.last_routine_ts or 0.0) - spent_ts) > 1 or spent_ts > now_ts + 60 or now_ts - spent_ts >= interval:
            return  # Last Routine is not the mark (a real watering since, or set by hand), a mark from the future, or out of the window
        state.rain_window_base_ts = spent_ts - interval
        state.rain_credit_marks = [[spent_ts, round(state.rain_credit_spent_mm, 2)]]

    def _rain_pool_elapsed(self) -> float:
        """How far back the rain credit looks, in seconds: since the last real watering,
        which a rain mark does not move."""
        state = self.store.state
        now_ts = dt_util.utcnow().timestamp()
        if self._chain_marks():
            return now_ts - (state.rain_window_base_ts or 0.0)
        return now_ts - (state.last_routine_ts or 0.0)

    def _chain_offset(self, elapsed_seconds: float) -> float:
        """The doses rain took that are still in the window: a dose leaves when the day
        it was taken on is no longer one of the days the credit counts."""
        today = dt_util.now().date()
        days = min(int(elapsed_seconds / 86400), self._routine_interval_days())
        total = 0.0
        newest = None  # the age in days of the newest mark still in the window
        for ts, mm in self._chain_marks():
            age = (today - dt_util.as_local(dt_util.utc_from_timestamp(ts)).date()).days
            if 0 <= age <= days:
                total += mm
                newest = age if newest is None else min(newest, age)
        if newest is None:
            return 0.0
        # The doses were paid for by rain up to the newest mark's day. Once that rain has
        # left the window the doses must not eat the rain that fell since: take off no
        # more than what is left of the rain up to that day.
        history = self.store.state.rain_day_history_mm
        paid_for = 0.0
        for age in range(newest, days + 1):
            mm = self.today_rain_mm() if age == 0 else (history[age - 1] if age - 1 < len(history) else 0.0)
            paid_for += mm * calc.rain_efficiency(
                mm, self.number("rain_eff_low"), self.number("rain_eff_mid"), self.number("rain_eff_high"),
                self.number("rain_ignore_below_mm"),
            )
        return round(min(total, paid_for), 2)

    def rain_offset_mm(self) -> float:
        """Rain that has already counted as a watering, still inside the rain
        credit's window and not followed by any other watering."""
        state = self.store.state
        if self._chain_marks():
            return self._chain_offset(self._rain_pool_elapsed())
        spent_ts = state.rain_credit_spent_ts
        if not spent_ts or state.rain_credit_spent_mm <= 0:
            return 0.0
        if (state.last_routine_ts or 0.0) > spent_ts + 1:
            return 0.0  # watered since: the credit window started again
        interval_days = self._routine_interval_days()
        if dt_util.utcnow().timestamp() - spent_ts > (interval_days + 1) * 86400:
            return 0.0
        return state.rain_credit_spent_mm

    def _rain_offset_in_window(self, elapsed_seconds: float) -> float:
        """The part of rain_offset_mm() that can still come back into the
        rain credit: the rain that was counted as a watering fell up to the
        mark (the day of the mark at the latest), and the credit window only
        reaches back as far as the days since the mark. Rain that fell after
        the mark is new and is never taken off, however big the offset is."""
        if self._chain_marks():
            return self._chain_offset(self._rain_pool_elapsed())
        offset = self.rain_offset_mm()
        if offset <= 0:
            return 0.0
        mark_day = dt_util.as_local(dt_util.utc_from_timestamp(self.store.state.rain_credit_spent_ts)).date()
        days_since_mark = (dt_util.now().date() - mark_day).days
        if days_since_mark <= 0:
            mm = self.today_rain_mm()
        else:
            history = self.store.state.rain_day_history_mm
            index = days_since_mark - 1  # the history starts at yesterday
            if index >= min(int(elapsed_seconds / 86400), self._routine_interval_days()) or index >= len(history):
                return 0.0  # the day of the mark is no longer in the window
            mm = history[index]
        credited = mm * calc.rain_efficiency(
            mm, self.number("rain_eff_low"), self.number("rain_eff_mid"), self.number("rain_eff_high"),
            self.number("rain_ignore_below_mm"),
        )
        return min(offset, credited)

    def _routine_plan(
        self, *, interval_fraction: float = 1.0, elapsed_seconds: float | None = None
    ) -> calc.RoutinePlan:
        """What a routine watering gives, on the zone's own settings: the dose
        for the interval (all of it, or `interval_fraction` of it for a run a
        dry probe brought forward), less the rain credit since the last
        watering. The one place the dose is worked out: the routine watering
        itself, the hourly "watered by the rain" check and the Status estimate
        all use it, so they can never disagree.

        Growth-stage auto-ramp (optional, off by default -- see
        growth_ramp_fraction), deficit mode and the mulch adjustment scale only
        the routine weekly targets (routine_target_scale), not the deep-soak
        depth target: they model "this plant needs less water overall right
        now", which is the routine cycle's job."""
        state = self.store.state
        scale = self.routine_target_scale()
        et_weekly = self.et_weekly_target_mm()
        if elapsed_seconds is None:
            elapsed_seconds = self._rain_pool_elapsed()
        root_zone = self.root_zone()
        gaps = self._routine_interval_settings(root_zone)
        return calc.plan_routine_irrigation(
            avg_peak_temp=self.effective_avg_peak_temp(),
            hot_threshold=self.number("hot_temp_threshold"),
            cool_threshold=self.number("cool_temp_threshold"),
            normal_weekly_mm=self.number("target_weekly_mm") * scale,
            hot_weekly_mm=self.number("target_weekly_hot_mm") * scale,
            cool_weekly_mm=self.number("target_weekly_cool_mm") * scale,
            flow_rate=self.number("flow_rate_mm_per_min"),
            days_elapsed=int(elapsed_seconds / 86400),
            today_rain_mm=self.today_rain_mm(),
            rain_day_history_mm=state.rain_day_history_mm,
            rain_eff_low=self.number("rain_eff_low"),
            rain_eff_mid=self.number("rain_eff_mid"),
            rain_eff_high=self.number("rain_eff_high"),
            pulse_count=max(int(round(self.number("routine_pulse_count"))), 1),
            min_pulse_minutes=self._routine_min_pulse(),
            weekly_target_override_mm=(et_weekly * scale) if et_weekly is not None else None,
            site=self.site,
            interval_fraction=interval_fraction,
            rain_offset_mm=self._rain_offset_in_window(elapsed_seconds),
            rain_ignore_below_mm=self.number("rain_ignore_below_mm"),
            normal_interval_days=gaps["normal_interval_days"],
            hot_interval_days=gaps["hot_interval_days"],
            max_interval_days=gaps["max_interval_days"],
            root_zone_mm=root_zone.taw_mm if root_zone else None,
        )

    def rain_credit_breakdown(self, plan: calc.RoutinePlan) -> tuple[float, float, float | None]:
        """(rain counted, of which already used up, when that was) for the Why?
        panel: the credit `plan` ended with is the first minus the second. What
        was used up is the dose of the last watering rain counted as."""
        state = self.store.state
        elapsed = self._rain_pool_elapsed()
        gross = calc.rain_deduction_mm(
            self.today_rain_mm(),
            state.rain_day_history_mm,
            int(elapsed / 86400),
            self.number("rain_eff_low"),
            self.number("rain_eff_mid"),
            self.number("rain_eff_high"),
            max_lookback_days=plan.interval_days,
            ignore_below_mm=self.number("rain_ignore_below_mm"),
        )
        used = max(gross - plan.eff_rain_mm, 0.0)
        return gross, used, (state.rain_credit_spent_ts if used >= 0.05 else None)

    def _record_rain_mark(self, now_ts: float, applied: float, dose_mm: float) -> None:
        """Rain counted as a routine watering at `now_ts`: the zone is watered as far as the
        interval goes, and one dose is taken off the rain credit. A mark keeps looking back
        to the last real watering, so the days of rain before it stay in the credit
        (1.7.7); a zone still carrying a mark written before that keeps the old way until
        that mark ends. `applied` is what was already taken off before this mark."""
        state = self.store.state
        chain = self._chain_marks()
        legacy = not chain and applied > 0
        if chain:
            base = state.rain_window_base_ts
            marks = chain[-7:]
        elif legacy:
            base, marks = None, []
        else:
            base, marks = state.last_routine_ts or 0.0, []
        state.last_routine_ts = now_ts
        if base is None:
            state.rain_credit_marks = []
            state.rain_window_base_ts = None
            state.rain_credit_spent_mm = round(applied + dose_mm, 2)
        else:
            marks.append((now_ts, round(dose_mm, 2)))
            state.rain_credit_marks = [[t, m] for t, m in marks]
            state.rain_window_base_ts = base
            state.rain_credit_spent_mm = round(sum(m for _t, m in marks), 2)
        state.rain_credit_spent_ts = now_ts

    async def _on_rain_credit_check(self, now=None) -> None:
        """Once an hour: if the rain since the last watering is already more
        than the next routine watering would give, the rain was the watering:
        the zone counts as watered now (its interval starts again, the Status
        and Why? say so) and the next scheduled run waits for its turn.
        Nothing runs, and no valve time or litres are counted."""
        state = self.store.state
        if not self.has_valve or self.paused or self._stopping or state.lock_on or self._runs or self._service_active:
            return
        await self._refresh_wu_rain()  # Weather Underground: fresh data first, as a watering does
        if self.today_rain_mm() <= 0 and not any(state.rain_day_history_mm):
            return  # no rain on record
        if await self._deep_soak_by_rain(dt_util.utcnow().timestamp()):
            return  # it counted as the routine watering too
        plan = self._routine_plan()
        if plan.interval_target_mm <= 0 or plan.eff_rain_mm < plan.interval_target_mm:
            return
        now_ts = dt_util.utcnow().timestamp()
        interval_days = self._routine_interval_days()
        spent_ts = state.rain_credit_spent_ts or 0.0
        if (
            now_ts - spent_ts < interval_days * 86400
            and (state.last_routine_ts or 0.0) <= spent_ts + 1  # no real watering since that mark
        ):
            return  # already counted this interval; what is left over waits for the next one
        applied = self._rain_offset_in_window(self._rain_pool_elapsed())
        # Only one dose counts as used: what the rain gave beyond it stays credited to the next watering.
        self._record_rain_mark(now_ts, applied, plan.interval_target_mm)
        await self._decide(
            "routine", "watered_by_rain",
            rain_mm=round(plan.eff_rain_mm + applied, 1), target_mm=round(plan.interval_target_mm, 1),
        )
        await self._log_event(
            event_type="Watered By Rain",
            status="INFO",
            target_mm=round(plan.interval_target_mm, 1),
            deducted_mm=round(plan.eff_rain_mm, 1),
            runtime=0,
            extra_log=f"Rain {plan.eff_rain_mm + applied:.1f} mm covered the {plan.interval_target_mm:.1f} mm a routine watering gives.",
        )

    async def mark_deep_soak_done(self) -> None:
        """The "Mark Deep Soak Done" button, for a zone with no rain measuring:
        the person saw enough rain fall (or soaked it by hand). Counts as a
        completed deep soak: the deep soak interval starts again, and as the
        routine watering too, like a deep soak that ran. No valve time."""
        now_ts = dt_util.utcnow().timestamp()
        state = self.store.state
        state.last_deep_soak_ts = now_ts
        state.last_routine_ts = now_ts
        await self.store.async_save()
        self._notify_status()
        await self._log_event(
            event_type="Deep Soak Marked Done",
            status="INFO",
            target_mm=0.0,
            deducted_mm=0.0,
            runtime=0,
            notify_phone=False,
            phone_title="",
            phone_msg="",
        )

    async def _deep_soak_by_rain(self, now_ts: float) -> bool:
        """The rain since the last deep soak is more than the deep soak target
        within 24 hours, or more than the target plus 5 mm within 72 hours:
        the rain was the deep soak. At most once a calendar day. Counts as a completed deep soak (and as
        the routine watering, as a deep soak does); nothing runs and no litres
        are counted."""
        state = self.store.state
        if not self.deep_soak_enabled:
            return False
        target = self.deep_soak_target_mm()
        if target <= 0:
            return False
        last = state.last_deep_soak_ts or 0.0
        if last and dt_util.as_local(dt_util.utc_from_timestamp(last)).date() == dt_util.now().date():
            return False  # counted (or soaked) today already: more rain the same day moves the next one no further
        rain = self.rain_since(max(last, now_ts - 86400.0))
        if rain < target:
            rain = self.rain_since(max(last, now_ts - 3 * 86400.0))
            if rain < target + DEEP_SOAK_RAIN_72H_EXTRA_MM:
                return False
        applied = self._rain_offset_in_window(self._rain_pool_elapsed())
        state.last_deep_soak_ts = now_ts
        # The routine's rain credit used one dose of this rain: not credited a second time.
        self._record_rain_mark(now_ts, applied, self._routine_plan().interval_target_mm)
        await self._decide("deep_soak", "watered_by_rain", rain_mm=round(rain, 1), target_mm=round(target, 1))
        await self._log_event(
            event_type="Deep Soak By Rain",
            status="INFO",
            target_mm=round(target, 1),
            deducted_mm=round(rain, 1),
            runtime=0,
            extra_log=f"Rain {rain:.1f} mm covered the {target:.1f} mm a deep soak gives.",
        )
        return True

    async def mark_watered(self) -> None:
        """The "Mark Watered" button: the person watered this zone by hand
        (hose, watering can). Counts as the latest watering so everything
        keyed on the last routine follows -- the routine interval, the
        rain-credit window, the next-run estimate and Days Until Next Run --
        and the next scheduled run doesn't water it again. Not ZoneFlow's
        own valve time, so it never counts toward the daily runtime cap or
        the summaries."""
        self.store.state.last_routine_ts = dt_util.utcnow().timestamp()
        await self.store.async_save()
        self._notify_status()
        await self._log_event(
            event_type="Manually Watered",
            status="INFO",
            target_mm=0.0,
            deducted_mm=0.0,
            runtime=0,
            notify_phone=False,
            phone_title="",
            phone_msg="",
        )

    @property
    def manual_rain_available(self) -> bool:
        """Manual rain is for outdoor zones without a rain gauge or
        Weather Underground."""
        return self.is_outdoor and not self.rain_counter_entity and not self.uses_wu

    async def add_manual_rain_from_number(self) -> None:
        """The "Add Manual Rain" button: adds the Manual Rain number's
        amount now, then sets the number back to 0."""
        amount = self.number("manual_rain_mm")
        if amount <= 0:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="manual_rain_zero")
        await self.add_manual_rain(amount)
        entity = self.numbers.get("manual_rain_mm")
        if entity is not None:
            await entity.async_set_metric_value(0.0)

    async def add_manual_rain(self, amount_mm: float, when_ts: float | None = None) -> None:
        """Rain read by hand from a simple gauge: `amount_mm` that fell at
        `when_ts` (default now, at most 14 days back). It counts like gauge
        rain for the rain credit, the rolling windows, deep soak and the
        dry-down -- but not for the 30-minute "raining now" checks, as it
        is entered after the fact. If the zone also has a rain gauge, the
        higher of the two counts, never the sum, so nothing is counted
        twice."""
        if not self.is_outdoor:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="manual_rain_not_outdoor")
        if not math.isfinite(amount_mm) or amount_mm <= 0:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="manual_rain_zero")
        now_ts = dt_util.utcnow().timestamp()
        when = now_ts if when_ts is None else when_ts
        if when > now_ts + 60:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="manual_rain_future")
        if when < now_ts - MANUAL_RAIN_MAX_AGE_MINUTES * 60:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="manual_rain_too_old")
        when = min(when, now_ts)
        state = self.store.state
        tracker = state.manual_rain_tracker()
        tracker.insert(when, amount_mm)
        state.save_manual_rain_tracker(tracker)
        # Rain on an earlier day: that day's total in the rain-credit history.
        day = dt_util.as_local(dt_util.utc_from_timestamp(when)).date()
        days_back = (dt_util.now().date() - day).days
        if 1 <= days_back <= len(state.rain_day_history_mm):
            start = dt_util.start_of_local_day(day).timestamp()
            end = dt_util.start_of_local_day(day + timedelta(days=1)).timestamp()
            index = days_back - 1
            state.rain_day_history_mm[index] = max(
                state.rain_day_history_mm[index], tracker.sum_between_mm(start, end)
            )
        first = not state.manual_rain_used
        state.manual_rain_used = True
        self._check_significant_rain()
        await self.store.async_save()
        if first:
            # The rain sensors are worth showing now (visibility.py).
            await visibility.async_apply(self.hass, self.entry, self)
        self._notify_status()
        await self._log_event(
            event_type="Manual Rain Added",
            status="INFO",
            target_mm=0.0,
            deducted_mm=0.0,
            runtime=0,
            notify_phone=False,
            phone_title="",
            phone_msg="",
            extra_log=f"{amount_mm:.1f} mm on {day.isoformat()}",
        )

    # ------------------------------------------------------------------
    # Fertilizing: the next date, the "Fertilized Today" button and the
    # reminder. Never changes the watering.
    # ------------------------------------------------------------------
    def next_fertilizing(self) -> datetime | None:
        """Last feed + the interval, or None before the first feed is
        recorded."""
        state = self.store.state
        if state.last_fertilizing_ts is None:
            return None
        last = dt_util.as_local(dt_util.utc_from_timestamp(state.last_fertilizing_ts))
        return calc.next_fertilizing(last, state.fertilizing_interval_months)

    def fertilizing_due(self) -> bool:
        due = self.next_fertilizing()
        return due is not None and due.date() <= dt_util.now().date()

    async def fertilized_today(self) -> None:
        """The "Fertilized Today" button: records a feed now."""
        self.store.state.last_fertilizing_ts = dt_util.utcnow().timestamp()
        await self.store.async_save()
        self._notify_status()
        await self._log_event(
            event_type="Fertilized", status="INFO", target_mm=0.0, deducted_mm=0.0, runtime=0
        )

    async def notify_plant_ready(self, plant_name: str) -> None:
        """A nursery plant has reached its "ready to move" day: one phone
        message (and a line in the log)."""
        await self._log_event(
            event_type="Plant Ready To Move",
            status="INFO",
            target_mm=0.0,
            deducted_mm=0.0,
            runtime=0,
            notify_phone=True,
            message="plant_ready",
            params={"zone": self.entry.title, "plant": plant_name},
        )

    async def _on_fertilize_check(self, now=None) -> None:
        """Each morning: on (or after) the due date, one phone reminder per
        feed -- not while the zone is paused (winter, holidays)."""
        state = self.store.state
        if not self.fertilizing_due() or self.paused:
            return
        if state.fertilize_reminded_for_ts == state.last_fertilizing_ts:
            return
        state.fertilize_reminded_for_ts = state.last_fertilizing_ts
        await self.store.async_save()
        due = self.next_fertilizing()
        await self._log_event(
            event_type="Fertilizing Due",
            status="INFO",
            target_mm=0.0,
            deducted_mm=0.0,
            runtime=0,
            notify_phone=True,
            message="fertilize_due",
            params={"zone": self.entry.title, "date": messages.when(self.hass, due, "date")},
        )

    async def _register_self_tune_signal(self, direction: str) -> None:
        """Record one "early" (a manual routine run that completed before
        the modeled interval said it was due) or "skip" (a Snooze Today
        press) signal, and nudge routine_drydown_days once the relevant
        streak hits SELF_TUNE_STREAK_THRESHOLD -- see const.py's SELF_TUNE_*
        comment for the full rationale. Either direction resets the other
        streak, so an early-then-skip (or vice versa) pattern never quietly
        carries partial progress toward the opposite nudge."""
        state = self.store.state
        if not state.self_tune_enabled:
            return  # switched off on the zone: presses are only presses
        step = self.number("self_tune_step_days")
        if direction == "early":
            state.self_tune_early_streak += 1
            state.self_tune_skip_streak = 0
            step_days = -step
            streak = state.self_tune_early_streak
        else:
            state.self_tune_skip_streak += 1
            state.self_tune_early_streak = 0
            step_days = step
            streak = state.self_tune_skip_streak

        if streak < max(int(round(self.number("self_tune_streak"))), 1):
            await self.store.async_save()
            return

        if direction == "early":
            state.self_tune_early_streak = 0
        else:
            state.self_tune_skip_streak = 0

        _, min_days, max_days, _, _ = NUMBER_DEFS["routine_drydown_days"]
        current_days = self.number("routine_drydown_days")
        new_days = calc.adjust_drydown_days(current_days, step_days, min_days, max_days)
        await self.store.async_save()

        if new_days == current_days:
            # Already sitting at the clamp boundary -- nothing to move and
            # nothing worth logging (the streak still reset above, so a new
            # streak has to build up again before this is re-evaluated).
            return

        number_entity = self.numbers.get("routine_drydown_days")
        if number_entity is not None:
            await number_entity.async_set_native_value(new_days)

        await self._log_event(
            event_type="Self-Tuning Adjustment",
            status="INFO",
            target_mm=0.0,
            deducted_mm=0.0,
            runtime=0,
            notify_phone=True,
            message="self_tune_shorter" if step_days < 0 else "self_tune_longer",
            params={"days": f"{new_days:g}"},
        )

    # ------------------------------------------------------------------
    # Logging: CSV row + phone notification (port of avocado_csv_logger)
    # ------------------------------------------------------------------
    async def _log_event(
        self,
        *,
        event_type: str,
        status: str,
        target_mm: float,
        deducted_mm: float,
        runtime: int,
        notify_phone: bool = False,
        phone_title: str = "",
        phone_msg: str = "",
        message: str | None = None,
        params: dict[str, Any] | None = None,
        level: str = LEVEL_INFO,
        extra_log: str | None = None,
        always_notify: bool = False,
    ) -> None:
        """One CSV row (English, for a stable log), and -- if asked for and
        the zone's notification level allows it -- a phone notification.
        `message` names a text in messages/<language>.json ("notify.<key>")
        filled with `params`; `level` is LEVEL_INFO or LEVEL_WARNING."""
        if message is not None:
            phone_title = messages.text(self.hass, f"notify.{message}.title", **(params or {}))
            phone_msg = messages.text(self.hass, f"notify.{message}.message", **(params or {}))
        windows = self.rain_windows()
        row = [
            dt_util.now().strftime("%Y-%m-%d %H:%M:%S"),
            event_type,
            status,
            f"{target_mm}",
            f"{deducted_mm}",
            f"{runtime}",
            f"3d: {windows['3d']:.1f}mm / 7d: {windows['7d']:.1f}mm",
        ]
        await self.hass.async_add_executor_job(self._write_csv_row, row)
        _LOGGER.info("ZoneFlow event: %s (%s)", event_type, status)
        if extra_log:
            _LOGGER.info(extra_log)

        if notify_phone and self.notify_entity and (always_notify or self._notify_allowed(level)):
            try:
                # A notify service that hangs must not hold a valve open (this
                # runs mid-run), so the call is bounded.
                async with asyncio.timeout(NOTIFY_TIMEOUT_SECONDS):
                    await self._send_phone_notification(message, phone_title, phone_msg)
            except TimeoutError:
                _LOGGER.warning("The phone notification for %s did not finish in %s s; moving on", event_type, NOTIFY_TIMEOUT_SECONDS)
            except Exception:  # noqa: BLE001 - never let a notify failure break irrigation logic
                _LOGGER.exception("Failed to send phone notification for %s", event_type)

        self.hass.bus.async_fire(EVENT_LOG, {"event_type": event_type, "status": status})

    async def _send_phone_notification(self, message: str | None, phone_title: str, phone_msg: str) -> None:
        verbs = notification_actions.ACTIONS_FOR_MESSAGE.get(message or "", ())
        legacy = notification_actions.legacy_service(self.hass, self.notify_entity) if verbs else None
        if legacy is not None:
            # The companion app's service takes action buttons.
            await self.hass.services.async_call(
                "notify",
                legacy,
                {
                    "title": phone_title,
                    "message": phone_msg,
                    "data": {
                        "tag": f"zoneflow_{self.entry.entry_id}",
                        "actions": notification_actions.build(self.hass, self.entry.entry_id, verbs),
                    },
                },
                blocking=True,
            )
        else:
            await self.hass.services.async_call(
                "notify",
                "send_message",
                {"entity_id": self.notify_entity, "title": phone_title, "message": phone_msg},
                blocking=True,
            )

    def _notify_allowed(self, level: str) -> bool:
        """The zone's Notifications setting: all, warnings only, or none."""
        setting = self.store.state.notify_level
        if setting == NOTIFY_NONE:
            return False
        if setting == NOTIFY_WARNINGS:
            return level == LEVEL_WARNING
        return True

    def _msg(self, path: str, **params: Any) -> str:
        return messages.text(self.hass, path, **params)

    # ------------------------------------------------------------------
    # Plain-language status (the Status sensor): what the zone is doing,
    # and why it did or didn't water
    # ------------------------------------------------------------------
    def add_status_listener(self, listener) -> Any:
        """Called whenever something the Status sensor shows changes.
        Returns the remover."""
        self._status_listeners.append(listener)
        return lambda: self._status_listeners.remove(listener)

    def _notify_status(self) -> None:
        # Called from inside watering cycles: a display problem must never
        # stop a cycle from finishing its bookkeeping.
        for listener in list(self._status_listeners):
            try:
                listener()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("ZoneFlow: could not update the status display")

    def summary_snapshot(self) -> dict[str, Any]:
        """The weekly counts as they are now (what a summary reports)."""
        state = self.store.state
        return {
            "runs": state.summary_runs,
            "minutes": state.summary_minutes,
            "mm": state.summary_mm,
            "liters": state.summary_liters,
            "skip_days": list(state.summary_skip_days),
        }

    async def reset_summary(self, reported: dict[str, Any] | None = None) -> None:
        """A weekly summary went out: take what it `reported` off the counts
        (a watering that finished while it was being sent stays for next
        week), or start from zero when None."""
        state = self.store.state
        state.summary_since_ts = dt_util.utcnow().timestamp()
        if reported is None:
            state.summary_runs, state.summary_minutes, state.summary_mm, state.summary_liters = 0, 0.0, 0.0, 0.0
            state.summary_skip_days = []
        else:
            state.summary_runs = max(state.summary_runs - reported["runs"], 0)
            state.summary_minutes = max(state.summary_minutes - reported["minutes"], 0.0)
            state.summary_mm = max(state.summary_mm - reported["mm"], 0.0)
            state.summary_liters = max(state.summary_liters - reported["liters"], 0.0)
            state.summary_skip_days = [d for d in state.summary_skip_days if d not in reported["skip_days"]]
        await self.store.async_save()

    def _count_for_summary(self, minutes: float, cycle: str, mm: float | None = None) -> None:
        """A completed watering: the weekly summary's counts (summary.py) and
        what the Last Water Delivered sensor shows -- the valve's minutes
        times the calibrated flow rate, like the Status sentence's amount, or
        `mm` when the flow meter measured it (1.8).
        Only completed cycles get here; interrupted or cancelled ones don't."""
        state = self.store.state
        if mm is None:
            mm = minutes * self.number("flow_rate_mm_per_min")
        state.summary_runs += 1
        state.summary_minutes += minutes
        state.summary_mm += mm
        state.last_cycle_applied_mm = round(mm, 2)
        state.last_cycle_kind = cycle
        state.last_cycle_runtime_min = minutes
        # The flow meter's litres, when it read both ends and counted
        # something (a meter that counts nothing while the valve was open is
        # not working: the Zone Flow estimate stands in).
        liters = self._run_liters or None
        if liters is None and self.number("zone_flow_l_min") > 0:
            liters = minutes * self.number("zone_flow_l_min")
        state.last_cycle_liters = round(liters, 1) if liters is not None else None
        self._add_to_water_ledger(mm, liters)

    def _add_to_water_ledger(self, mm: float, liters: float | None) -> None:
        ledger = self.store.state.water_ledger
        if not isinstance(ledger, dict):
            ledger = self.store.state.water_ledger = {}
        today = dt_util.now().date()
        day = ledger.setdefault(today.isoformat(), {"mm": 0.0, "l": 0.0})
        day["mm"] = day.get("mm", 0.0) + mm
        if liters is not None:
            day["l"] = day.get("l", 0.0) + liters
        cutoff = (today - timedelta(days=WATER_LEDGER_DAYS)).isoformat()
        for key in [k for k in ledger if k < cutoff]:
            del ledger[key]

    def water_used(self) -> dict[str, float]:
        """Water applied over the last 30 days (today included) and this
        calendar year: mm and litres. Litres cover the runs whose volume was
        known (a flow meter, or a Zone Flow setting at the time)."""
        ledger = self.store.state.water_ledger
        today = dt_util.now().date()
        month_start = (today - timedelta(days=29)).isoformat()
        year_start = today.replace(month=1, day=1).isoformat()
        out = {"mm_30d": 0.0, "liters_30d": 0.0, "mm_year": 0.0, "liters_year": 0.0}
        for key, day in (ledger.items() if isinstance(ledger, dict) else []):
            if key >= year_start:
                out["mm_year"] += day.get("mm", 0.0)
                out["liters_year"] += day.get("l", 0.0)
            if key >= month_start:
                out["mm_30d"] += day.get("mm", 0.0)
                out["liters_30d"] += day.get("l", 0.0)
        return out

    @property
    def has_water_volume(self) -> bool:
        """True once litres are known: a flow meter, a Zone Flow, or litres
        already recorded."""
        if self.flow_meter_entity or self.number("zone_flow_l_min") > 0:
            return True
        ledger = self.store.state.water_ledger
        return any(day.get("l", 0.0) > 0 for day in ledger.values()) if isinstance(ledger, dict) else False

    def _record_decision(self, cycle: str, code: str, **params: Any) -> None:
        """What a due cycle decided (`cycle` is "routine" or "deep_soak").
        Raw metric numbers and timestamps are stored, so the sentence
        follows the zone's current units and language when it's shown."""
        if not isinstance(self.store.state.decisions, dict):
            self.store.state.decisions = {}
        self.store.state.decisions[cycle] = {
            "code": code,
            "ts": dt_util.utcnow().timestamp(),
            "params": params,
        }
        # For the weekly summary: the days a due watering was held back and
        # didn't happen after all (a later watering that day takes the day
        # off again). Not a "run now" press, and not a run cut short by a
        # reload or shutdown.
        state = self.store.state
        today = dt_util.now().date().isoformat()
        if code in ("done", "watered_by_rain"):
            if today in state.summary_skip_days:
                state.summary_skip_days.remove(today)
        elif not code.startswith("waiting") and not self._manual_press and not self._stopping and not self.paused:
            if today not in state.summary_skip_days:
                # (Only the last few weeks matter, whenever the summary is sent.)
                state.summary_skip_days = [*state.summary_skip_days[-27:], today]
        self._notify_status()

    async def _decide(self, cycle: str, code: str, **params: Any) -> None:
        self._record_decision(cycle, code, **params)
        await self.store.async_save()

    def next_watering(self) -> tuple[float | None, float | None]:
        """(next routine, next deep soak) as timestamps, either None when
        it can't be dated. Models the time gates only -- interval, rain
        dry-down and soil moisture -- not rain credit or the forecast. A
        deep soak that is due but held back by a wet fortnight (its 14-day
        rain ceiling) is left out until it can run."""
        state = self.store.state
        now_ts = dt_util.utcnow().timestamp()
        routine_next, _ = self.routine_next_estimate()
        deep_next = None
        if self.deep_soak_enabled and (state.last_deep_soak_ts is not None or state.last_routine_ts is not None):
            deep_next = calc.estimate_next_deep_soak(
                state.last_deep_soak_ts,
                self.number("deep_soak_interval_days"),
                state.last_significant_rain_ts,
                self.number("deep_soak_drydown_days"),
                now_ts,
            )
            deep_next = self._stretch_deep_soak_ts(deep_next)
            if deep_next <= now_ts and self.rain_windows()["14d"] >= self.number("deep_soak_rain_threshold"):
                deep_next = None
        return routine_next, deep_next

    def next_slot(self, cycle: str, after_ts: float) -> float:
        """The first time `cycle`'s schedule fires at or after `after_ts`
        (its fixed clock time, or sunrise/sunset plus the offset) -- a cycle
        that is due only runs then."""
        if cycle == "deep_soak":
            mode, offset, fixed = self.deep_soak_sun_mode, self.deep_soak_sun_offset_minutes, self.deep_soak_time
        else:
            mode, offset, fixed = self.routine_sun_mode, self.routine_sun_offset_minutes, self.routine_time
        after = dt_util.utc_from_timestamp(after_ts)
        sun = {
            SUN_MODE_BEFORE_SUNRISE: ("sunrise", -offset),
            SUN_MODE_AFTER_SUNRISE: ("sunrise", offset),
            SUN_MODE_BEFORE_SUNSET: ("sunset", -offset),
            SUN_MODE_AFTER_SUNSET: ("sunset", offset),
        }.get(mode)
        if sun is not None:
            event, minutes = sun
            shift = timedelta(minutes=minutes)
            try:
                return (get_astral_event_next(self.hass, event, after - shift) + shift).timestamp()
            except (ValueError, TypeError):  # e.g. no sunrise at all (polar day)
                pass
        local = dt_util.as_local(after)
        slot = datetime.combine(local.date(), fixed, tzinfo=local.tzinfo)
        if slot < local:
            slot = datetime.combine(local.date() + timedelta(days=1), fixed, tzinfo=local.tzinfo)
        return dt_util.as_utc(slot).timestamp()

    def _when(self, ts: float, style: str | None = None) -> str:
        moment = dt_util.as_local(dt_util.utc_from_timestamp(ts))
        if style is None:
            within_week = abs(ts - dt_util.utcnow().timestamp()) < 6 * 86400
            style = "weekday_time" if within_week else "datetime"
        return messages.when(self.hass, moment, style)

    def _decision_params(self, cycle: str, decision: dict[str, Any]) -> dict[str, Any]:
        """A stored decision's numbers as text: *_mm in the zone's units,
        *_ts as a local date/time."""
        params: dict[str, Any] = {}
        stored = decision.get("params")
        for key, value in (stored if isinstance(stored, dict) else {}).items():
            if key.endswith("_mm") and isinstance(value, (int, float)):
                params[key[:-3]] = units.depth_text(value, self.imperial)
            elif key.endswith("_ts") and isinstance(value, (int, float)):
                params[key[:-3]] = self._when(value)
            elif key.endswith("_c") and isinstance(value, (int, float)):
                params[key[:-2]] = units.temp_text(value, self.imperial)
            elif key.endswith("_kmh") and isinstance(value, (int, float)):
                params[key[:-4]] = units.speed_text(value, self.imperial)
            else:
                params[key] = value
        params["cycle"] = self._msg(f"cycle.{cycle}")
        params["time"] = self._when(decision["ts"], "time")
        return params

    def _scheduled_next(self, not_before: float) -> tuple[float | None, float | None]:
        """(routine, deep soak): the scheduled run at which each cycle will
        next be due -- the same due checks the cycles use (interval minus
        its 6-hour buffer, rain dry-down, soil moisture), moved to the
        cycle's next scheduled time at or after `not_before`. None when it
        can't be dated."""
        state = self.store.state
        routine_est, source = self.routine_next_estimate()
        routine = None
        if routine_est is not None:
            if source == "schedule":
                interval = self._routine_interval_days()
                drydown_end = (state.last_significant_rain_ts or 0.0) + self.number("routine_drydown_days") * 86400
                routine_est = max(
                    (state.last_routine_ts or 0.0) + interval * 86400 - self._routine_buffer(), drydown_end
                )
            routine = self.next_slot("routine", max(routine_est, not_before))
        _, deep_est = self.next_watering()
        deep = None
        if deep_est is not None:
            if state.last_deep_soak_ts is not None:
                drydown_end = (state.last_significant_rain_ts or 0.0) + self.number("deep_soak_drydown_days") * 86400
                deep_est = max(
                    state.last_deep_soak_ts
                    + self.number("deep_soak_interval_days") * 86400
                    - self._deep_buffer(),
                    drydown_end,
                )
                deep_est = self._stretch_deep_soak_ts(deep_est)
            deep = self.next_slot("deep_soak", max(deep_est, not_before))
        return routine, deep

    def _today_decision(self) -> tuple[str, dict[str, Any]] | None:
        """The latest decision made today, if it can be shown."""
        decisions = self.store.state.decisions
        if not isinstance(decisions, dict):
            return None
        today = dt_util.now().date()
        latest: tuple[str, dict[str, Any]] | None = None
        for cycle, decision in decisions.items():
            if cycle not in ("routine", "deep_soak") or not isinstance(decision, dict):
                continue
            ts, code = decision.get("ts"), decision.get("code")
            if not isinstance(ts, (int, float)) or not isinstance(code, str):
                continue
            if not messages.has(self.hass, f"status.{code}"):
                continue  # e.g. a code from another version
            if dt_util.as_local(dt_util.utc_from_timestamp(ts)).date() != today:
                continue
            if latest is None or ts > latest[1]["ts"]:
                latest = (cycle, decision)
        return latest

    def status(self) -> dict[str, Any]:
        """The Status sensor: one sentence for people, plus a stable code
        for automations. In order: running now; snoozed; what a cycle
        decided today (watered, skipped and why); a hold that is on right
        now (wet soil, rain dry-down); otherwise when it waters next."""
        state = self.store.state
        now_ts = dt_util.utcnow().timestamp()
        snoozed = self._is_snoozed_today()
        not_before = now_ts
        if snoozed:
            tomorrow = dt_util.start_of_local_day() + timedelta(days=1)
            not_before = max(now_ts, dt_util.as_utc(tomorrow).timestamp())
        routine_next, deep_next = self._scheduled_next(not_before)
        if routine_next is not None and deep_next is not None and deep_next <= routine_next:
            # A completed deep soak counts as the routine watering too, so the routine
            # that follows it is a full interval after the soak, not the slot beside it.
            routine_next = self.next_slot(
                "routine",
                max(routine_next, deep_next + self._routine_interval_days() * 86400 - self._routine_buffer()),
            )
        next_ts, next_cycle = routine_next, "routine"
        if deep_next is not None and (routine_next is None or deep_next < routine_next):
            next_ts, next_cycle = deep_next, "deep_soak"
        if next_ts is None and state.last_routine_ts is None:
            # A new zone: its first due run (the routine, or a deep soak
            # scheduled earlier) at its next scheduled time.
            next_ts, next_cycle = self.next_slot("routine", not_before), "routine"
            if self.deep_soak_enabled:
                deep_first = self.next_slot("deep_soak", not_before)
                if deep_first < next_ts:
                    next_ts, next_cycle = deep_first, "deep_soak"
        result: dict[str, Any] = {
            "code": None,
            "text": "",
            "cycle": None,
            "decided_at": None,
            "next_watering": dt_util.utc_from_timestamp(next_ts).isoformat() if next_ts is not None else None,
            "next_cycle": next_cycle if next_ts is not None else None,
            "next_routine": dt_util.utc_from_timestamp(routine_next).isoformat() if routine_next is not None else None,
            "next_deep_soak": dt_util.utc_from_timestamp(deep_next).isoformat() if deep_next is not None else None,
        }

        def estimate(cycle: str | None) -> str | None:
            """What the next watering is expected to give, as text (None when it can't be said)."""
            mm = self.next_amount_mm(cycle)
            return units.depth_text(mm, self.imperial) if mm is not None and mm >= 0.5 else None

        drydown_end = (state.last_significant_rain_ts or 0.0) + self.number("routine_drydown_days") * 86400
        drydown_on = state.last_significant_rain_ts is not None and drydown_end > now_ts

        def with_drydown(text: str) -> str:
            """The rain dry-down holds the routine watering until it ends: say so beside
            whatever else happened, so a later event never hides why it is waiting."""
            if not drydown_on:
                return text
            return f"{text} · {self._msg('status.waiting_drydown', until=self._when(drydown_end))}"

        def other_next(text: str) -> str:
            """Both cycles are dated: the later one follows the first, so the
            routine and the deep soak are never mistaken for each other."""
            if routine_next is None or deep_next is None:
                return text
            if next_cycle == "deep_soak":
                return self._msg("status.with_next", status=text, when=self._when(routine_next))
            return self._msg("status.with_next_deep_soak", status=text, when=self._when(deep_next))

        def with_next(text: str) -> str:
            if next_ts is None:
                return text
            key = "with_next_deep_soak" if next_cycle == "deep_soak" else "with_next"
            return other_next(self._msg(f"status.{key}", status=text, when=self._when(next_ts)))

        if self._service_active and self._service_counted:
            result.update(
                code="watering", cycle="manual_water",
                text=self._msg("status.watering", cycle=self._msg("cycle.manual_water")),
            )
            return result
        if self._service_active:
            result.update(code="service_run", text=self._msg("status.service_run"))
            return result
        if self._waiting_pump_kind is not None:
            result.update(
                code="waiting_pump",
                cycle=_CYCLE_KEYS.get(self._waiting_pump_kind),
                text=self._msg("status.waiting_pump", cycle=self._cycle_name(self._waiting_pump_kind)),
            )
            return result
        if state.lock_on:
            if self._runs and self._cycle_kind:
                result.update(
                    code="watering",
                    cycle=_CYCLE_KEYS.get(self._cycle_kind),
                    text=self._msg("status.watering", cycle=self._cycle_name(self._cycle_kind)),
                )
            else:
                result.update(code="lock_held", text=self._msg("status.lock_held"))
            return result
        if self.paused:
            until = state.pause_until_ts if state.paused else None
            result.update(
                code="paused",
                next_watering=None,
                next_cycle=None,
                next_routine=None,
                next_deep_soak=None,
                text=(
                    self._msg("status.paused_until", until=self._when(until, "datetime"))
                    if until is not None
                    else self._msg("status.paused")
                    if state.paused
                    else self._msg("status.paused_house", house=self.parent_entry.title if self.parent_entry else "")
                    if self.paused_by() == "house"
                    else self._msg("status.paused_area", area=self.garden_area or "")
                ),
            )
            return result
        if snoozed:
            result.update(code="snoozed", text=with_next(self._msg("status.snoozed")))
            return result

        latest = self._today_decision()
        if latest is not None:
            cycle, decision = latest
            code = decision["code"]
            if code in WAITING_HOLD_CODES and cycle not in self._hold_held:
                # No re-check pending any more (it ended, or after a restart).
                code = None if code == "waiting_deep_soak" else "skipped_" + code[len("waiting_"):]
            if code is None:
                latest = None
        if latest is not None:
            text = self._msg(f"status.{code}", **self._decision_params(cycle, decision))
            result.update(
                code=code,
                cycle=cycle,
                decided_at=dt_util.utc_from_timestamp(decision["ts"]).isoformat(),
                # (a frost re-check comes before any scheduled time)
                text=text if code in WAITING_HOLD_CODES else with_next(
                    text if code == "skipped_drydown" else with_drydown(text)
                ),
            )
            return result

        if self.soil_moisture_status() == "wet":
            raw = self.soil_moisture_raw()
            result.update(
                code="waiting_soil_wet",
                text=with_next(with_drydown(self._msg("status.waiting_soil_wet", pct=f"{raw:.0f}" if raw is not None else "?"))),
            )
            return result
        if drydown_on:
            result.update(
                code="waiting_drydown",
                text=with_next(self._msg("status.waiting_drydown", until=self._when(drydown_end))),
            )
            return result
        amount = estimate(next_cycle) if next_ts is not None else None
        if state.last_routine_ts is None and next_ts is not None:
            key = "first_run_deep_soak" if next_cycle == "deep_soak" else "first_run"
            text_key = f"{key}_amount" if amount else key
            result.update(code="first_run", text=self._msg(f"status.{text_key}", when=self._when(next_ts), amount=amount))
            return result
        if next_ts is not None:
            key = "next_deep_soak" if next_cycle == "deep_soak" else "next"
            text_key = f"{key}_amount" if amount else key
            text = self._msg(f"status.{text_key}", when=self._when(next_ts), amount=amount)
            result.update(code=key, text=other_next(text))
            return result
        result.update(code="idle", text=self._msg("status.idle"))
        return result

    def next_amount_mm(self, cycle: str | None) -> float | None:
        """What the next watering is expected to give (mm), as it looks now: a
        deep soak gives its target; a routine watering gives the dose its
        settings call for, less the rain credit so far. None for a zone with
        nothing to water with."""
        if not self.has_valve:
            return None
        if cycle == "deep_soak":
            return self.deep_soak_target_mm()
        try:
            return self._routine_plan().needed_mm
        except Exception:  # noqa: BLE001 -- only an estimate: never let it break the Status sentence
            _LOGGER.debug("%s: could not estimate the next watering", self.entry.title, exc_info=True)
            return None

    def _cycle_name(self, kind: str) -> str:
        key = _CYCLE_KEYS.get(kind)
        return self._msg(f"cycle.{key}") if key else kind

    def _write_csv_row(self, row: list[str]) -> None:
        try:
            with open(self.csv_path, "a", newline="", encoding="utf-8") as handle:
                csv.writer(handle).writerow(row)
        except OSError:
            _LOGGER.exception("Could not write ZoneFlow CSV log to %s", self.csv_path)
