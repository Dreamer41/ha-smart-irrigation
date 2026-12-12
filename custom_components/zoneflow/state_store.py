"""Persisted state for the ZoneFlow integration.

Replaces the input_datetime / input_boolean helpers and the rain_day_1-10 /
outdoor_peak_day_1-3 input_number "shift registers" that the YAML automation
used as its memory. All of it lives in one Store file so it survives HA
restarts, same as those helpers did (they're `restore: true` / persisted by
HA's own state machine).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DEFAULT_DEMAND_MODEL, DEFAULT_SUN_EXPOSURE, DEMAND_MODEL_FAO56, DEFAULT_FERTILIZING_INTERVAL, DEFAULT_HEALTH_STATUS, DEFAULT_MULCH_STATUS, DOMAIN, RAIN_HISTORY_DEPTH_DAYS, STORAGE_VERSION
from .rain_tracker import RainWindowTracker


@dataclass
class IrrigationState:
    # Timestamps (epoch seconds), None until first occurrence
    last_deep_soak_ts: float | None = None
    last_routine_ts: float | None = None
    last_significant_rain_ts: float | None = None
    # When the last heavy-rain alert was actually sent (one per storm).
    last_significant_rain_alert_ts: float | None = None
    # 1.7.9: set when Last Significant Rain is edited by hand; rain before it no longer counts toward a dry-down restart.
    drydown_counted_from_ts: float | None = None

    # rain_day_1 (yesterday) .. rain_day_10, shifted at 23:59:50
    rain_day_history_mm: list[float] = field(default_factory=lambda: [0.0] * RAIN_HISTORY_DEPTH_DAYS)
    # outdoor_peak_day_1 (yesterday) .. outdoor_peak_day_3
    peak_temp_day_history_c: list[float | None] = field(default_factory=lambda: [None, None, None])
    # Matching daily-minimum register (same shift timing, same depth), added
    # for the Hargreaves ET0 estimate. Unlike the peak register it never
    # carries a fallback value forward -- a day with no readings stays None
    # and is simply left out of the ET0 average.
    min_temp_day_history_c: list[float | None] = field(default_factory=lambda: [None, None, None])

    # Today's in-progress bookkeeping (reset at local midnight)
    today_date_iso: str | None = None
    # The day the 23:59:50 shift last closed into the day histories (1.8): a restart across that
    # moment is caught up from this, so a day's rain and temperatures are not lost.
    last_shift_date_iso: str | None = None
    # FAO-56 (1.8): today's time-weighted climate readings, one DayAggregate dict per input
    # ("humidity", "wind", "solar", "weather_humidity", "weather_wind"), and the closed days'
    # ET0 with what each input came from, newest first.
    day_aggregates: dict = field(default_factory=dict)
    et0_day_history: list = field(default_factory=list)
    last_alive_ts: float | None = None  # a heartbeat: where a crash's downtime begins
    today_peak_temp_c: float | None = None
    today_min_temp_c: float | None = None
    rain_midnight_baseline_mm: float = 0.0

    # Rain counter reset/glitch handling (calculations.track_tip_total):
    # an ever-growing tip total built from the raw counter, the last raw
    # count seen, and -- after the count went down -- where it was before
    # and when, so a quick jump back can be recognised as a glitch.
    rain_counter_total_tips: float | None = None
    rain_counter_last_tips: float | None = None
    rain_counter_drop_from: float | None = None
    rain_counter_drop_ts: float | None = None
    rain_counter_since_drop_tips: float = 0.0
    # The mm-per-tip the stored rain samples (and today's baseline) were
    # recorded with; they are rescaled when the calibration changes
    # (controller._align_rain_calibration).
    rain_samples_mm_per_tip: float | None = None
    # Which sensor and type the rain history belongs to ("type|entity"): it
    # starts again when either changes (controller._reset_rain_if_source_changed).
    rain_source_signature: str | None = None
    # Rain-rate sensors: the last rate (mm/h) and when, to add up rate x time.
    rain_rate_last_mm_h: float | None = None
    rain_rate_last_ts: float | None = None

    # Mutex / safety
    lock_on: bool = False
    lock_set_ts: float | None = None
    # The valve the lock was taken for. If a cycle's valve can't be confirmed
    # closed the lock is kept, and the restart safety check closes THIS valve
    # -- even if the zone's valve setting has changed since.
    lock_valve: str | None = None
    abort_on: bool = False

    # Rolling rain window tracker (own dataclass, serialized separately)
    rain_samples: list[list[float]] = field(default_factory=list)

    # Edge-detection memory for the significant-rain thresholds, so restarts
    # don't spuriously re-fire "just crossed the threshold" logic; not in the
    # original YAML (numeric_state triggers keep this implicitly) but needed
    # here since we evaluate the thresholds on a timer instead.
    rain_threshold_flags: dict[str, bool] = field(
        default_factory=lambda: {"24h": False, "4d": False, "7d": False}
    )

    # Forecast gate: how many consecutive scheduled runs in a row have been
    # held off because rain was forecast, and when the streak started (used
    # to measure "no rain actually fell since then" against the per-zone
    # forecast_dry_override_days number). Deep soak and routine are tracked
    # independently since they run on different schedules.
    forecast_deep_soak_skip_count: int = 0
    forecast_deep_soak_skip_start_ts: float | None = None
    forecast_routine_skip_count: int = 0
    forecast_routine_skip_start_ts: float | None = None

    # Growth-stage auto-ramp (optional, off by default) -- set via the
    # "Planting / Transplant Date" datetime entity. None means "not set",
    # in which case the ramp is never applied regardless of the configured
    # profile, same as leaving the other three "last event" fields unset.
    planting_date_ts: float | None = None

    # Rolling same-day total across BOTH cycles, backing the max-daily-
    # runtime safety cap. Reset at local midnight alongside the other
    # "today" bookkeeping (see ZoneFlowController._start_new_day).
    today_runtime_minutes: float = 0.0

    # Most recent completed cycle's measured water use, from the optional
    # flow-meter entity (None if no flow meter is configured, or if the
    # meter's reading couldn't be read at both ends of the cycle).
    last_cycle_water_liters: float | None = None
    # The last completed watering as ZoneFlow applied it (its minutes x the
    # calibrated flow rate): what the Last Water Delivered sensor shows.
    # None until the first cycle completes under a version that records it.
    last_cycle_applied_mm: float | None = None
    last_cycle_kind: str | None = None  # "routine" or "deep_soak"
    # The same watering in litres (the flow meter's, else minutes x Zone Flow);
    # None when neither is known.
    last_cycle_liters: float | None = None
    # Water used per local day (1.6.5): {"2026-10-05": {"mm": 12.0, "l": 480.0}}.
    # "l" only counts runs whose litres were known; about 400 days are kept.
    water_ledger: dict = field(default_factory=dict)
    last_cycle_runtime_min: float | None = None

    # Live dashboard overrides (select.py) -- both are pure convenience
    # layers on top of the config-flow/planting-date-driven values, not a
    # replacement for them. None/"auto" always means "behave exactly as
    # before this feature existed."
    soil_type_override: str | None = None
    # Same for drainage and slope (they shape the cycle-and-soak pulses).
    drainage_override: str | None = None
    slope_override: str | None = None
    growth_stage_mode: str = "auto"

    # Live override of the growth-ramp profile itself (which curve this
    # zone follows), same "checked first, no reload" pattern as
    # soil_type_override -- lets a person switch to "custom" (or back) from
    # the dashboard instead of Settings -> Configure. None means "use the
    # config-flow/options value," exactly as before this existed.
    growth_ramp_profile_override: str | None = None

    # Pure human journal fields (select.py / text.py) -- see const.py's
    # HEALTH_STATUS_OPTIONS comment. Nothing in the controller reads either
    # one; they exist purely for a person to record how the zone's actually
    # doing, with no effect on scheduling or watering amounts.
    health_status: str = DEFAULT_HEALTH_STATUS
    health_notes: str = ""

    # Fertilizing journal -- same pure-journal rule as the health fields
    # directly above (see const.py's FERTILIZING_INTERVAL_OPTIONS comment).
    # last_fertilizing_ts is None until someone records a feed.
    last_fertilizing_ts: float | None = None
    fertilizing_interval_months: str = DEFAULT_FERTILIZING_INTERVAL
    # The feed (its last_fertilizing_ts) the due reminder was sent for:
    # one reminder per feed.
    fertilize_reminded_for_ts: float | None = None

    # Which routine weekly-target model this zone uses -- see const.py's
    # DEMAND_MODEL_* comment. Defaults to the original temperature tiers.
    demand_model: str = DEFAULT_DEMAND_MODEL
    # 1.8: the crop whose FAO-56 season curve gives this zone's crop factor (an id of data/crop_kc.json);
    # empty = the fixed Crop Factor slider. An id that no longer exists reads as empty.
    kc_crop: str = ""
    delivery_mode: str = "time"  # 1.8: Watering Stops On (const.DELIVERY_*)
    flow_close_lag_l: float = 0.0  # litres that still flow after the close command (learned)
    flow_learned_mm_per_min: float | None = None  # the flow rate measured by flow-mode runs
    flow_learned_runs: int = 0
    master_test_ts: float | None = None  # 1.8: the master valve's last monthly self-test
    master_test_ok: bool | None = None
    fao56_offer_declined: bool = False  # 1.8.5: "Keep my current model" was chosen: the FAO-56 offer is not made again
    high_flow_latch: bool = False  # 1.8.3: a zone without a master valve stopped for a burst pipe stays closed until Reset Lock
    master_valve_latch: str | None = None  # 1.8: why the master valve was closed for safety (until Reset Lock)
    wetted_method: str | None = None  # 1.8: the irrigation method the Wetted Share was last set from
    kc_climate_adjust: bool = True  # FAO-56 eq. 62: follow the zone's measured wind and humidity
    sun_exposure: str = DEFAULT_SUN_EXPOSURE
    # Whether this zone's soil is mulched -- see const.py's MULCH_STATUS_*
    # comment. Defaults to "mulched" (no adjustment) so an existing zone's
    # watering doesn't change on upgrade.
    mulch_status: str = DEFAULT_MULCH_STATUS
    # Deficit mode (regulated deficit irrigation) -- a runtime toggle like
    # the demand model, plus an optional end date after which it switches
    # itself off.
    deficit_enabled: bool = False
    deficit_until_ts: float | None = None

    # Soil-moisture "wet" holds: when a routine run that was due was first
    # skipped for wet soil (ended by a fresh not-wet reading, or by a
    # routine run actually starting), and whether this hold's "check the
    # probe" / "probe looks frozen" alerts have gone out.
    wet_hold_since_ts: float | None = None
    wet_hold_alerted: bool = False
    wet_hold_frozen_alerted: bool = False

    # The (platform, translation key) pairs this zone hid last time, so it
    # only hides/unhides on a change -- see visibility.py.
    auto_hidden: list[list[str]] = field(default_factory=list)

    # Which phone notifications this zone sends (select.py's Notifications):
    # "all", "warnings" (only things that need a look) or "none".
    notify_level: str = "all"

    # What each cycle ("routine", "deep_soak") last decided when it was due:
    # {"code", "ts", "params"} -- the Status sensor's "why".
    decisions: dict[str, dict] = field(default_factory=dict)

    # The Pause switch (switch.py): no watering while on. When it was
    # switched on, and when a pause last ended (so the "overdue" warning
    # doesn't count the paused weeks).
    paused: bool = False
    paused_since_ts: float | None = None
    pause_ended_ts: float | None = None
    # The Paused Until date (datetime.py): Pause switches itself off then.
    pause_until_ts: float | None = None

    # Weekly summary (summary.py): the weekday it's sent ("off", "mon".."sun")
    # and what happened since the last one.
    summary_day: str = "off"
    summary_since_ts: float | None = None
    summary_runs: int = 0
    summary_minutes: float = 0.0
    summary_mm: float = 0.0
    summary_liters: float = 0.0
    # Local dates (ISO) a due watering was held back and didn't happen.
    summary_skip_days: list[str] = field(default_factory=list)

    # Repairs (issues.py): since when (timestamp) each entity this zone uses
    # has been offline -- kept across restarts, which would otherwise start
    # the count over.
    offline_since: dict[str, float] = field(default_factory=dict)

    # The settings a zone was started with (const.CONF_START_STATE) were put in place.
    initial_applied: bool = False

    # Snooze Today (button.py's ZoneFlowSnoozeTodayButton): the local
    # calendar date (ISO "YYYY-MM-DD") this snooze applies to, or None
    # when not snoozed. Compared against the local date at each cycle's
    # run-gate, not a timestamp/countdown, so it always means "skip
    # whichever of today's scheduled runs hasn't happened yet" regardless
    # of what time of day the button was pressed, and it can never leak
    # into skipping tomorrow's run by drifting past a fixed duration.
    snooze_date_iso: str | None = None

    # Self-tuning intervals (controller.py's _register_self_tune_signal) --
    # see const.py's SELF_TUNE_* comment. Two independent rolling counts,
    # each reset by the other, so a mixed pattern of presses never quietly
    # accumulates toward a threshold on either side.
    self_tune_early_streak: int = 0
    # 1.7.2: rain that already counted as a routine watering ("watered by the
    # rain"), so the same rain is not credited again to the next one.
    rain_credit_spent_mm: float = 0.0
    rain_credit_spent_ts: float | None = None
    # 1.7.7: the rain credit rolls. A rain mark does not wipe the days before it: the
    # window keeps starting at the last real watering (`rain_window_base_ts`) and each
    # mark only takes one dose off it. `rain_credit_marks` is [[time, mm], ...] since then.
    rain_window_base_ts: float | None = None
    rain_credit_marks: list = field(default_factory=list)
    self_tune_skip_streak: int = 0

    # --- 1.6 greenhouse / indoor climate (greenhouse.py) ---
    # The Greenhouse control switch: off leaves every device alone (misters
    # are switched off first).
    greenhouse_enabled: bool = True
    mist_at_night: bool = False
    mist_trigger: str = "any"
    # "" = follow the climate preset; else open / closed / leave.
    ventilation_failsafe: str = ""
    # "" = off, or follow the outside temperature when there is an outside
    # sensor; else off / limited / outside (greenhouse_logic).
    heater_failsafe: str = ""
    # Misting pulses of the last hour: [end_ts, seconds], and today's total.
    mist_pulses: list[list[float]] = field(default_factory=list)
    mist_today_date_iso: str | None = None
    mist_today_seconds: float = 0.0
    # Misting stopped by itself because a mister would not switch off: it
    # stays stopped until Reset Irrigation Lock is pressed.
    mist_halted: bool = False
    # Per role: when ZoneFlow last changed it (minimum on / off times) and
    # until when a person's own switching is respected (manual hold).
    gh_changed_ts: dict[str, float] = field(default_factory=dict)
    gh_hold_until: dict[str, float] = field(default_factory=dict)
    # 1.6.1 Auto Resume: on = a hold ends after Auto Resume After; off = it
    # lasts until the Resume Automatic button is pressed.
    gh_auto_resume: bool = True

    # 1.7.4 When Soil Gets Wet During Watering: "finish" = a routine watering
    # always gives its planned pulses (as before); "stop" = it stops between
    # pulses once the soil probe reads the wet threshold or more.
    soil_wet_action: str = "finish"

    # 1.7.4 Self-tuning on/off (it was always on), and how long the last routine /
    # deep soak run took, so the "due" buffer covers a run that takes hours (the
    # stamp is for the last_*_ts it belongs to; a later stamp from something else
    # makes it stale).
    self_tune_enabled: bool = True
    # Check my setup warnings the person chose to ignore (item ids, e.g. "flow"): a
    # warning stays in the list but no longer counts, and its Repairs notice goes away.
    check_ignored: list[str] = field(default_factory=list)
    last_routine_run_seconds: float = 0.0
    last_routine_run_for_ts: float | None = None
    last_deep_run_seconds: float = 0.0
    last_deep_run_for_ts: float | None = None

    # --- 1.6.1 skip journal (controller._journal_skip) ---
    # One entry per watering skipped for forecast rain: {ts, cycle,
    # forecast_mm, actual_mm, paid_off}. actual_mm/paid_off stay None until
    # judged 48 h later (paid_off stays None when the zone has no rain data).
    forecast_skip_journal: list[dict] = field(default_factory=list)

    # --- 1.6.1 manual rain (controller.add_manual_rain) ---
    # Rain read by hand from a simple gauge, kept apart from the rain
    # gauge's samples (whose total is rebuilt from the tip counter).
    manual_rain_samples: list[list[float]] = field(default_factory=list)
    # Set by the first entry: the rain sensors are shown from then on.
    manual_rain_used: bool = False

    # --- 1.8 rain estimated from a binary rain sensor (controller._count_sensor_rain) ---
    # Cumulative mm, added as the sensor stays wet; and since when it has been counted.
    sensor_rain_samples: list[list[float]] = field(default_factory=list)
    rain_sensor_wet_since: float | None = None
    # When the rain sensor began its current wet spell: kept across restarts (Home Assistant restarts
    # the sensor's last_changed), so a sensor stuck wet is told even when Home Assistant restarts daily.
    rain_sensor_wet_start_ts: float | None = None

    def rain_tracker(self) -> RainWindowTracker:
        return RainWindowTracker.from_persisted(self.rain_samples)

    def save_rain_tracker(self, tracker: RainWindowTracker) -> None:
        self.rain_samples = tracker.as_persisted()

    def manual_rain_tracker(self) -> RainWindowTracker:
        return RainWindowTracker.from_persisted(self.manual_rain_samples)

    def save_manual_rain_tracker(self, tracker: RainWindowTracker) -> None:
        self.manual_rain_samples = tracker.as_persisted()

    def sensor_rain_tracker(self) -> RainWindowTracker:
        return RainWindowTracker.from_persisted(self.sensor_rain_samples)

    def save_sensor_rain_tracker(self, tracker: RainWindowTracker) -> None:
        self.sensor_rain_samples = tracker.as_persisted()


SCHEDULED_SAVE_DELAY_SECONDS = 10.0


class IrrigationStateStore:
    """Thin async wrapper around HA's Store for IrrigationState."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._store: Store = Store(hass, STORAGE_VERSION, f"{DOMAIN}_{entry_id}")
        self.state = IrrigationState()
        # Set when the zone unloads: a reloaded zone has its own store, and a
        # leftover task of the old one must never overwrite what it loaded.
        self.closed = False
        self._save_asked_at: float | None = None

    async def async_load(self) -> IrrigationState:
        raw = await self._store.async_load()
        if raw:
            # Merge to tolerate future fields being added without migration.
            # Merge onto the defaults so fields added later need no
            # migration, and drop keys this version doesn't know (e.g. after
            # a downgrade) instead of failing to load the zone.
            merged = asdict(IrrigationState())
            merged.update({k: v for k, v in raw.items() if k in merged})
            self.state = IrrigationState(**merged)
        else:
            # A brand-new zone (nothing saved yet) starts on FAO-56 (1.8). A saved zone keeps its
            # model, even one saved before the model was stored: it is offered the switch instead.
            self.state.demand_model = DEMAND_MODEL_FAO56
        return self.state

    async def async_save(self) -> None:
        if self.closed:
            return
        self._save_asked_at = None  # this write takes the place of a delayed one
        await self._store.async_save(asdict(self.state))

    def schedule_save(self, delay: float = SCHEDULED_SAVE_DELAY_SECONDS) -> None:
        """Save in a few seconds, once, for state that changes often (a rain sample, a temperature
        reading): many events in a row make one write. A later `async_save` (an unload, a safety
        change) supersedes it, and Home Assistant writes it out when it stops."""
        if self.closed:
            return
        # Home Assistant moves a delayed save's deadline back every time it is asked again, so a
        # sensor that reports every few seconds would keep it from ever writing. Ask once; the
        # write then comes `delay` seconds after the first change. A flag that outlived its write
        # (an `async_save` took its place) expires after a few delays.
        now = self._store.hass.loop.time()
        if self._save_asked_at is not None and now - self._save_asked_at < delay * 3:
            return
        self._save_asked_at = now

        def data() -> dict:
            self._save_asked_at = None
            return asdict(self.state)

        self._store.async_delay_save(data, delay)
