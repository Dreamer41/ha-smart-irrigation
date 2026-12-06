"""Opening, closing and reading a zone's valve, whatever kind of entity it is (1.8).

A zone's valve can be a `switch` (on / off) or a `valve` entity (open / closed, and
opening / closing while it moves). This module is the only place in the zone code that
knows the difference; everything else asks "is it open?" and "is it confirmed closed?".

Calls keep the zone's own semantics: blocking service calls with no time limit of their
own, and errors are raised to the caller, exactly as the switch-only code did.
"""
from __future__ import annotations

import asyncio
import logging
import math

from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

_LOGGER = logging.getLogger(__name__)


class ValveUnavailable(HomeAssistantError):
    """The valve was offline when it was asked to open: nothing was sent, it was never opened."""

# 1.8.3: a safety path must never wait for ever on one device that does not answer.
DEVICE_CALL_TIMEOUT_SECONDS = 30

OFFLINE = ("unavailable", "unknown")
# A valve entity that is moving (opening or closing) may let water through: it counts as open.
OPEN_STATES = ("on", "open", "opening", "closing")
CLOSED_STATES = ("off", "closed")


def domain_of(entity_id: str) -> str:
    return entity_id.split(".", 1)[0]


OPENSPRINKLER = "opensprinkler"
_OS_SWITCH_PART = "_switch_station_enabled_"
_OS_RUNNING_PART = "_binary_sensor_station_running_"
OS_MAX_RUN_SECONDS = 64800
OS_START_CONFIRM_SECONDS = 30  # how long a station may take to report that it is running (it is polled)
OS_CLOSE_CONFIRM_SECONDS = 30  # and to report that it stopped
OPEN_CONFIRM_SECONDS = 15  # how long a switch or valve may take to report open after the command (1.8.3)


def is_opensprinkler_station(hass: HomeAssistant, entity_id: str) -> bool:
    """A station of an OpenSprinkler controller (1.8.2). Its switch only enables or disables the
    station: to water, the station is run for a time with the integration's own service."""
    if domain_of(entity_id) != "switch":
        return False
    entry = er.async_get(hass).async_get(entity_id)
    return entry is not None and entry.platform == OPENSPRINKLER and _OS_SWITCH_PART in (entry.unique_id or "")


def state_entity(hass: HomeAssistant, entity_id: str) -> str:
    """The entity that tells whether the valve is open. Normally the valve itself; for an
    OpenSprinkler station its "Station Running" sensor (the switch stays on while idle)."""
    if is_opensprinkler_station(hass, entity_id):
        registry = er.async_get(hass)
        unique_id = registry.async_get(entity_id).unique_id.replace(_OS_SWITCH_PART, _OS_RUNNING_PART)
        running = registry.async_get_entity_id("binary_sensor", OPENSPRINKLER, unique_id)
        sensor = registry.async_get(running) if running else None
        if sensor is not None and sensor.disabled_by is None:  # a disabled sensor never reports a state
            return running
    return entity_id


def opensprinkler_controller(hass: HomeAssistant, entity_id: str) -> str | None:
    """The OpenSprinkler controller (its config entry id) a station belongs to, else None. The
    controller runs one station at a time, so its zones must take turns (1.8.3)."""
    if not is_opensprinkler_station(hass, entity_id):
        return None
    return er.async_get(hass).async_get(entity_id).config_entry_id


def get_state(hass: HomeAssistant, entity_id: str) -> State | None:
    return hass.states.get(state_entity(hass, entity_id))


def is_open(state: State | None) -> bool:
    """On, open, or moving: water may be running."""
    return state is not None and state.state in OPEN_STATES


def is_closed(state: State | None) -> bool:
    """Reports off / closed. Offline, unknown and moving are not closed."""
    return state is not None and state.state in CLOSED_STATES


def is_offline(state: State | None) -> bool:
    return state is not None and state.state in OFFLINE


async def async_open(
    hass: HomeAssistant, entity_id: str, run_seconds: float | None = None, *, confirm: bool = False
) -> None:
    """Open the valve. `run_seconds` is how long an OpenSprinkler station is run for (it needs a
    time; ZoneFlow closes it sooner when the pulse ends); other valves ignore it. `confirm`: a watering
    pulse is only a pulse once the valve reports open: an offline valve is refused, and one that does
    not report open within `OPEN_CONFIRM_SECONDS` is an error (1.8.3). Home Assistant silently skips
    an unavailable entity, so without this a run would "water" a valve that never opened."""
    if confirm and not is_opensprinkler_station(hass, entity_id):
        before = hass.states.get(entity_id)
        if before is not None and before.state == "unavailable":  # "unknown" is a valve that has not reported yet: it is tried
            raise ValveUnavailable(f"{entity_id} is unavailable: it cannot be opened")
    if is_opensprinkler_station(hass, entity_id):
        running = state_entity(hass, entity_id)
        if running == entity_id:
            raise HomeAssistantError(
                f"{entity_id}: its OpenSprinkler 'Station Running' sensor was not found (is it disabled?), "
                "so ZoneFlow could not tell that the station is watering"
            )
        if hass.states.get(running) is None:
            raise HomeAssistantError(f"{entity_id}: the 'Station Running' sensor {running} has no state, so ZoneFlow could not tell that the station is watering")
        enabled = hass.states.get(entity_id)
        if enabled is not None and enabled.state == "off":
            raise HomeAssistantError(f"{entity_id} is a disabled OpenSprinkler station: turn it on first")
        seconds = int(min(OS_MAX_RUN_SECONDS, max(1, math.ceil(OS_MAX_RUN_SECONDS if run_seconds is None else run_seconds))))
        await hass.services.async_call(
            OPENSPRINKLER, "run", {"entity_id": entity_id, "run_seconds": seconds}, blocking=True
        )
        # A station that is disabled, or queued behind another one, does not start: say so, rather
        # than time a watering that is not happening.
        for _ in range(int(OS_START_CONFIRM_SECONDS / 0.5)):
            if is_open(hass.states.get(running)):
                return
            await asyncio.sleep(0.5)
        raise HomeAssistantError(f"{entity_id} did not start (another station running, or the controller busy?)")
    elif domain_of(entity_id) == "valve":
        await hass.services.async_call("valve", "open_valve", {"entity_id": entity_id}, blocking=True)
        await _confirm_open(hass, entity_id, confirm)
    else:
        await hass.services.async_call("switch", "turn_on", {"entity_id": entity_id}, blocking=True)
        await _confirm_open(hass, entity_id, confirm)


async def _confirm_open(hass: HomeAssistant, entity_id: str, confirm: bool) -> None:
    if not confirm or hass.states.get(entity_id) is None:
        return
    for _ in range(int(OPEN_CONFIRM_SECONDS / 0.5)):
        if is_open(hass.states.get(entity_id)):
            return
        await asyncio.sleep(0.5)
    raise HomeAssistantError(f"{entity_id} did not report open after the command")


async def async_close(hass: HomeAssistant, entity_id: str) -> None:
    if is_opensprinkler_station(hass, entity_id):
        await hass.services.async_call(OPENSPRINKLER, "stop", {"entity_id": entity_id}, blocking=True)
    elif domain_of(entity_id) == "valve":
        await hass.services.async_call("valve", "close_valve", {"entity_id": entity_id}, blocking=True)
    else:
        await hass.services.async_call("switch", "turn_off", {"entity_id": entity_id}, blocking=True)


async def async_close_bounded(hass: HomeAssistant, entity_id: str) -> bool:
    """Close the valve for a safety path, giving the device `DEVICE_CALL_TIMEOUT_SECONDS`. True when
    the call returned; False when it raised or did not answer in time (the caller then checks the
    valve's state and goes on with the rest of the safety work either way)."""
    try:
        await asyncio.wait_for(async_close(hass, entity_id), DEVICE_CALL_TIMEOUT_SECONDS)
        return True
    except Exception as err:  # noqa: BLE001 - a device may raise anything; a timeout is one of them
        _LOGGER.warning("Closing %s did not complete (%s)", entity_id, type(err).__name__)
        return False
