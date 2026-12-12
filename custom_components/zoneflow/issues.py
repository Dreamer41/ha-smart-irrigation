"""Problems a person should fix, shown in Settings -> System -> Repairs
(Home Assistant's issue registry) as well as in the log:

- the zone's valve has been unavailable for an hour (nothing can water);
- a sensor the zone uses has been offline for three days (the zone carries
  on without it -- README "When a sensor misbehaves" -- but it should be
  looked at);
- the phone notify target no longer exists;
- the emitter flow rate is still the untouched default (the one number
  that must be right; a person whose emitters really are 0.24 mm/min can
  ignore the issue).

Each zone is checked hourly and at startup; an issue disappears by itself
once the problem is gone.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
import homeassistant.util.dt as dt_util

from . import units
from .const import (
    DEMAND_MODEL_ET,
    DEMAND_MODEL_TIERS,
    DOMAIN,
    NUMBER_DEFAULTS,
    REPAIR_NOTIFY_MISSING_SECONDS,
    REPAIR_SENSOR_OFFLINE_SECONDS,
    REPAIR_VALVE_OFFLINE_SECONDS,
)

if TYPE_CHECKING:
    from .controller import ZoneFlowController

LEARN_MORE = "https://zoneflowirrigation.com/docs/sensors"
OFFLINE = ("unavailable", "unknown")


SENSOR_ROLES = ("temperature", "rain_gauge", "rain_sensor", "soil_moisture", "pump_power", "flow_meter", "weather")
ALL_KEYS = (
    "valve_unavailable",
    "notify_missing",
    "flow_rate_default",
    "fao56_offer",
    "rain_sensor_stuck",
    "shared_valve",
    "greenhouse_sensor",
    "greenhouse_outside_sensor",
    "greenhouse_device",
    "greenhouse_mist_halted",
    "greenhouse_on_backup_sensor",
    "greenhouse_sensor_mismatch",
    *(f"sensor_offline_{r}" for r in SENSOR_ROLES),
)
# Flow rates within this of the default count as "never calibrated" (an
# imperial zone saves its display value, which comes back a hair off).
FLOW_DEFAULT_TOLERANCE = 0.0005


def _issue_id(entry_id: str, key: str) -> str:
    return f"{entry_id}_{key}"


def _offline_for(controller: ZoneFlowController, entity_id: str, *, missing_only: bool = False) -> float | None:
    """Seconds `entity_id` has been offline (missing from Home Assistant,
    or -- unless `missing_only` -- unavailable or unknown), or None while
    it's fine. Measured from when ZoneFlow first found it offline, kept in
    the zone's saved state so a restart doesn't start the count over."""
    now = dt_util.utcnow().timestamp()
    since_map = controller.store.state.offline_since
    state = controller.hass.states.get(entity_id)
    fine = state is not None and (missing_only or state.state not in OFFLINE)
    if fine:
        if since_map.pop(entity_id, None) is not None:
            controller.hass.async_create_task(controller.store.async_save())
        return None
    if entity_id not in since_map:
        since = now
        if state is not None:
            since = min(now, state.last_changed.timestamp())
        since_map[entity_id] = since
        controller.hass.async_create_task(controller.store.async_save())
    return now - since_map[entity_id]


def _set(
    hass: HomeAssistant, controller: ZoneFlowController, key: str, raised: bool, *, fix: dict[str, str] | None = None, **kwargs
) -> None:
    """Raise or clear an issue. `fix` makes it fixable: it is handed to the
    fix flow in repairs.py (which zone, what to fix)."""
    issue_id = _issue_id(controller.entry.entry_id, key)
    if not raised:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    ir.async_create_issue(
        hass, DOMAIN, issue_id, is_fixable=fix is not None,
        data={"entry_id": controller.entry.entry_id, **fix} if fix is not None else None, **kwargs,
    )


def _sensors(controller: ZoneFlowController) -> dict[str, str | None]:
    return {
        # A crop's temperature is its greenhouse's sensor: reported there once.
        "temperature": None if controller.is_crop else controller.outdoor_temp_entity,
        "rain_gauge": controller.rain_counter_entity,
        "rain_sensor": controller.rain_sensor_entity,  # 1.8.3: a dead one used to leave the zone watering in rain unnoticed
        "soil_moisture": controller.soil_moisture_entity,
        "pump_power": controller.pump_power_entity,
        "flow_meter": controller.flow_meter_entity,
        "weather": controller.weather_entity,
    }


# The Check my setup warning (item id) whose Repairs notice goes away when the person ignores it.
IGNORABLE_SENSOR_ROLES = {
    "temperature": "temperature", "soil": "soil_moisture", "pump": "pump_power", "weather": "weather",
}


def async_check(controller: ZoneFlowController) -> None:
    """Raise or clear this zone's issues."""
    hass = controller.hass
    zone = controller.entry.title
    ignored = set(controller.store.state.check_ignored)
    ignored_roles = {role for item, role in IGNORABLE_SENSOR_ROLES.items() if item in ignored}

    # A paused zone isn't watering: a valve or sensor switched off for the
    # winter isn't a problem to report.
    paused = controller.paused
    offline = _offline_for(controller, controller.valve_entity) if controller.valve_entity and not paused else None
    _set(
        hass,
        controller,
        "valve_unavailable",
        offline is not None and offline >= REPAIR_VALVE_OFFLINE_SECONDS,
        severity=ir.IssueSeverity.ERROR,
        translation_key="valve_unavailable",
        translation_placeholders={"zone": zone, "entity": controller.valve_entity or ""},
    )

    for role, entity_id in _sensors(controller).items():
        offline = _offline_for(controller, entity_id) if entity_id and not paused else None
        _set(
            hass,
            controller,
            f"sensor_offline_{role}",
            offline is not None and offline >= REPAIR_SENSOR_OFFLINE_SECONDS and role not in ignored_roles,
            severity=ir.IssueSeverity.WARNING,
            translation_key="sensor_offline",
            translation_placeholders={"zone": zone, "entity": entity_id or "", "days": f"{(offline or 0) / 86400:.0f}"},
            learn_more_url=LEARN_MORE,
            fix={"kind": "sensor", "role": role, "entity": entity_id or ""},
        )

    notify = controller.notify_entity
    # A notify entity has no "unavailable" worth reporting -- only gone.
    missing = _offline_for(controller, notify, missing_only=True) if notify else None
    _set(
        hass,
        controller,
        "notify_missing",
        missing is not None and missing >= REPAIR_NOTIFY_MISSING_SECONDS and "notify" not in ignored,
        severity=ir.IssueSeverity.WARNING,
        translation_key="notify_missing",
        translation_placeholders={"zone": zone, "entity": notify or ""},
        fix={"kind": "notify", "entity": notify or ""},
    )

    # Config-flow validation blocks this for zones set up (or reconfigured)
    # after that check existed; this catches zones that already shared a
    # valve before then. Two zones on the same valve entity race each
    # other's switch.turn_on/turn_off unless they also happen to share a
    # pump_id/pump_power_entity (see controller.py's _pump_lock_key).
    sibling = None
    if controller.valve_entity:
        for other_id, other in hass.data.get(DOMAIN, {}).items():
            if other_id != controller.entry.entry_id and getattr(other, "valve_entity", None) == controller.valve_entity:
                sibling = other.entry.title
                break
    _set(
        hass,
        controller,
        "shared_valve",
        sibling is not None,
        severity=ir.IssueSeverity.WARNING,
        translation_key="shared_valve",
        translation_placeholders={"zone": zone, "entity": controller.valve_entity or "", "other_zone": sibling or ""},
        learn_more_url=LEARN_MORE,
    )

    flow = controller.numbers.get("flow_rate_mm_per_min")
    value = getattr(flow, "metric_value", None)
    untouched = (
        controller.has_valve and value is not None
        and abs(value - NUMBER_DEFAULTS["flow_rate_mm_per_min"]) < FLOW_DEFAULT_TOLERANCE
        and "flow" not in controller.store.state.check_ignored  # "this is my real flow rate": ignored in Check my setup
    )
    _set(
        hass,
        controller,
        "flow_rate_default",
        untouched,
        severity=ir.IssueSeverity.WARNING,
        translation_key="flow_rate_default",
        translation_placeholders={"zone": zone},
        learn_more_url="https://zoneflowirrigation.com/docs/getting-started",
        fix={"kind": "flow_rate"},
    )

    _set(
        hass,
        controller,
        "rain_sensor_stuck",
        controller.rain_sensor_stuck(),
        severity=ir.IssueSeverity.WARNING,
        translation_key="rain_sensor_stuck",
        translation_placeholders={"zone": zone, "entity": controller.rain_sensor_entity or ""},
    )

    _check_fao56_offer(controller)


def _check_fao56_offer(controller: ZoneFlowController) -> None:
    """1.8: a watering zone on temperature tiers or the ET curve with two weeks of FAO-56 days
    on record is offered the switch, with both weekly amounts. Never switched without a yes."""
    comparison = (
        controller.fao56_comparison()
        if controller.has_valve and controller.demand_model in (DEMAND_MODEL_TIERS, DEMAND_MODEL_ET)
        and not controller.store.state.fao56_offer_declined
        else None
    )
    current, fao = comparison if comparison is not None else (0.0, 0.0)
    imperial = controller.imperial
    _set(
        controller.hass,
        controller,
        "fao56_offer",
        comparison is not None,
        severity=ir.IssueSeverity.WARNING,
        translation_key="fao56_offer",
        translation_placeholders={
            "zone": controller.entry.title,
            "current": units.depth_text(current, imperial),
            "fao56": units.depth_text(fao, imperial),
        },
        fix={"kind": "fao56"},
    )


def async_prune(controller: ZoneFlowController) -> None:
    """At setup: drop issues (and offline records) for entities the zone
    no longer uses, e.g. a sensor just removed under Configure."""
    hass = controller.hass
    entry_id = controller.entry.entry_id
    in_use = {e for e in (controller.valve_entity, controller.notify_entity, *_sensors(controller).values()) if e}
    for role, entity_id in _sensors(controller).items():
        if not entity_id:
            ir.async_delete_issue(hass, DOMAIN, _issue_id(entry_id, f"sensor_offline_{role}"))
    if not controller.notify_entity:
        ir.async_delete_issue(hass, DOMAIN, _issue_id(entry_id, "notify_missing"))
    state = controller.store.state
    state.offline_since = {k: v for k, v in state.offline_since.items() if k in in_use}


def async_remove(hass: HomeAssistant, entry_id: str) -> None:
    """The zone was deleted or disabled: its issues go with it."""
    for key in ALL_KEYS:
        ir.async_delete_issue(hass, DOMAIN, _issue_id(entry_id, key))
