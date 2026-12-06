"""ZoneFlow — native port of the confirmed-final HA automation."""
from __future__ import annotations

import voluptuous as vol
import asyncio
import logging

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import ATTR_DEVICE_ID, ATTR_ENTITY_ID, Platform
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.components import websocket_api
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.service import async_register_admin_service

import homeassistant.util.dt as dt_util

from . import calibration, frontend, issues, location, notification_actions, plant_actions, plant_api, plants as plants_module, presets, summary, units, visibility
from . import greenhouse as greenhouse_module
from . import area as area_module
from .area import AREA_SHARED_KEYS, AreaController
from .const import (
    AREA_DATA_KEY,
    AREA_NAME_MAX_LENGTH,
    CONF_AREA_ID,
    CONF_AREA_MM_PER_TIP,
    CONF_ENTRY_TYPE,
    CONF_PARENT_ZONE,
    CONF_DEEP_SOAK_SUN_MODE,
    CONF_DEEP_SOAK_SUN_OFFSET_MINUTES,
    CONF_DEEP_SOAK_TIME,
    CONF_RAIN_SOURCE,
    CONF_ROUTINE_SUN_MODE,
    CONF_ROUTINE_SUN_OFFSET_MINUTES,
    CONF_ROUTINE_TIME,
    CONF_USE_WU,
    CONF_ZONE_TYPE,
    CROP_INHERITED_KEYS,
    DOMAIN,
    ENTRY_TYPE_AREA,
    ENTRY_TYPE_WU,
    PLATFORMS,
    READY_DAYS_MAX,
    SUN_MODE_OPTIONS,
    WU_DATA_KEY,
)
from .controller import ZoneFlowController
from .devices import zone_device

SERVICE_RUN_DEEP_SOAK = "run_deep_soak"
SERVICE_RUN_ROUTINE = "run_routine_irrigation"
SERVICE_RESET_LOCK = "reset_lock"
SERVICE_TEST_PULSE = "test_pulse"
SERVICE_SNOOZE_TODAY = "snooze_today"
SERVICE_SEND_WEEKLY_SUMMARY = "send_weekly_summary"
SERVICE_ADD_RAIN = "add_rain"
SERVICE_CREATE_AREA = "create_area"
SERVICE_ADD_PLANT = "add_plant"
SERVICE_MOVE_PLANT = "move_plant"
SERVICE_REMOVE_PLANT = "remove_plant"
SERVICE_SET_MAIN_PLANT = "set_main_plant"
SERVICE_RENAME_PLANT = "rename_plant"
SERVICE_ADD_PLANT_NOTE = "add_plant_note"
SERVICE_SET_PLANT_READY = "set_plant_ready"
SERVICE_SAVE_PRESET = "save_preset"
SERVICE_WATER_NOW = "water_now"
SERVICE_CALIBRATE_FLOW = "calibrate_flow"
SERVICE_COPY_SETTINGS = "copy_settings"
SERVICE_DELETE_PRESET = "delete_preset"
SERVICE_SET_SCHEDULE = "set_schedule"
SERVICE_DELETE_ZONE = "delete_zone"

# These five are domain-level services, not entity-platform services, so
# Home Assistant's automatic area/device -> entity expansion (the thing
# that makes e.g. light.turn_on with an area_id "just work") does not apply
# here -- we resolve device_id/entity_id -> zone ourselves in
# _resolve_controller. area_id targeting isn't supported yet; device_id or
# entity_id (any entity belonging to the zone's device) both work from the
# UI's target picker.
_ZONE_TARGET_FIELDS = {
    vol.Optional(ATTR_DEVICE_ID): vol.All(cv.ensure_list, [cv.string]),
    vol.Optional(ATTR_ENTITY_ID): cv.entity_ids,
}
ZONE_TARGET_SCHEMA = vol.Schema(_ZONE_TARGET_FIELDS)
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
AREA_READY_KEY = "zoneflow_area_ready"
_LOGGER = logging.getLogger(__name__)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Serve the dashboard cards as soon as the integration loads, before any
    zone sets up: Home Assistant shows dashboards while it is still starting,
    and the sooner the cards are there, the fewer pages open without them
    (frontend.py has the rest)."""
    await frontend.async_register(hass)
    websocket_api.async_register_command(hass, plant_api.ws_plants)
    websocket_api.async_register_command(hass, plant_api.ws_plant_water)
    websocket_api.async_register_command(hass, plant_api.ws_check)
    websocket_api.async_register_command(hass, plant_api.ws_check_ignore)
    websocket_api.async_register_command(hass, plant_api.ws_why)
    return True


TEST_PULSE_SCHEMA = vol.Schema(
    {
        vol.Optional("seconds", default=10): vol.All(int, vol.Range(min=1, max=120)),
        **_ZONE_TARGET_FIELDS,
    }
)


ADD_RAIN_SCHEMA = vol.Schema(
    {
        # In the zone's units: mm, or inches on an imperial zone.
        vol.Required("amount"): vol.All(vol.Coerce(float), vol.Range(min=0.01, max=500)),
        vol.Optional("when"): cv.datetime,
        **_ZONE_TARGET_FIELDS,
    }
)


CREATE_AREA_SCHEMA = vol.Schema(
    {
        vol.Required("name"): vol.All(cv.string, vol.Length(max=AREA_NAME_MAX_LENGTH)),
        **_ZONE_TARGET_FIELDS,
    }
)


_OLD_MAIN = vol.In(plant_actions.OLD_MAIN_CHOICES)
ADD_PLANT_SCHEMA = vol.Schema(
    {
        vol.Required("name"): cv.string,
        vol.Optional("plant_type"): cv.string,
        vol.Optional("old_main"): _OLD_MAIN,
        vol.Optional("ready_days"): vol.All(vol.Coerce(int), vol.Range(min=0, max=READY_DAYS_MAX)),
        vol.Optional("planted"): cv.date,
        **_ZONE_TARGET_FIELDS,
    }
)
SET_PLANT_READY_SCHEMA = vol.Schema(
    {
        vol.Required("plant_id"): cv.string,
        vol.Optional("ready_days"): vol.All(vol.Coerce(int), vol.Range(min=0, max=READY_DAYS_MAX)),
        vol.Optional("planted"): cv.date,
    }
)
MOVE_PLANT_SCHEMA = vol.Schema(
    {
        vol.Required("plant_id"): cv.string,
        vol.Optional("old_main"): _OLD_MAIN,
        vol.Optional("use_plant_settings", default=False): cv.boolean,
        **_ZONE_TARGET_FIELDS,
    }
)
SET_MAIN_PLANT_SCHEMA = vol.Schema(
    {vol.Required("plant_id"): cv.string, vol.Optional("use_plant_settings", default=False): cv.boolean}
)
RENAME_PLANT_SCHEMA = vol.Schema({vol.Required("plant_id"): cv.string, vol.Required("name"): cv.string})
SET_SCHEDULE_SCHEMA = vol.Schema(
    {
        vol.Optional("routine_time"): cv.time,
        vol.Optional("deep_soak_time"): cv.time,
        vol.Optional("routine_sun_mode"): vol.In(SUN_MODE_OPTIONS),
        vol.Optional("routine_sun_offset_minutes"): vol.All(vol.Coerce(float), vol.Range(min=0, max=180)),
        vol.Optional("deep_soak_sun_mode"): vol.In(SUN_MODE_OPTIONS),
        vol.Optional("deep_soak_sun_offset_minutes"): vol.All(vol.Coerce(float), vol.Range(min=0, max=180)),
        **_ZONE_TARGET_FIELDS,
    }
)
WATER_NOW_SCHEMA = vol.Schema(
    {vol.Optional("minutes", default=10): vol.All(vol.Coerce(float), vol.Range(min=1, max=900)), **_ZONE_TARGET_FIELDS}
)
CALIBRATE_FLOW_SCHEMA = vol.Schema(
    {
        # In the zone's units: litres (gallons), m2 (ft2).
        vol.Required("volume"): vol.All(vol.Coerce(float), vol.Range(min=0.01)),
        vol.Required("area"): vol.All(vol.Coerce(float), vol.Range(min=0.1)),
        vol.Optional("minutes", default=15): vol.All(vol.Coerce(float), vol.Range(min=1, max=240)),
        **_ZONE_TARGET_FIELDS,
    }
)
SAVE_PRESET_SCHEMA = vol.Schema({vol.Required("name"): cv.string, **_ZONE_TARGET_FIELDS})
COPY_SETTINGS_SCHEMA = vol.Schema(
    {
        vol.Optional("source_device_id"): cv.string,
        vol.Optional("preset"): cv.string,
        **_ZONE_TARGET_FIELDS,
    }
)
DELETE_PRESET_SCHEMA = vol.Schema({vol.Required("name"): cv.string})
PLANT_ID_SCHEMA = vol.Schema({vol.Required("plant_id"): cv.string})
PLANT_NOTE_SCHEMA = vol.Schema({vol.Required("plant_id"): cv.string, vol.Required("text"): cv.string})


def _date_ts(day) -> float | None:
    """A date from a service call, as the start of that day (local time)."""
    return dt_util.start_of_local_day(day).timestamp() if day is not None else None


def _zone_entry_for_target(hass: HomeAssistant, call: ServiceCall) -> ConfigEntry:
    """The one zone a call names, exactly (a device, or an entity of one),
    loaded or not. Unlike _resolve_controller it never falls back to "the only
    zone": a destructive call must hit what it names, or nothing."""
    device_ids: set[str] = set(call.data.get(ATTR_DEVICE_ID) or [])
    ent_reg = er.async_get(hass)
    for entity_id in call.data.get(ATTR_ENTITY_ID) or []:
        entity_entry = ent_reg.async_get(entity_id)
        if entity_entry and entity_entry.device_id:
            device_ids.add(entity_entry.device_id)
    dev_reg = dr.async_get(hass)
    zones: dict[str, ConfigEntry] = {}
    for device_id in device_ids:
        device = dev_reg.async_get(device_id)
        for entry_id in device.config_entries if device else ():
            entry = hass.config_entries.async_get_entry(entry_id)
            if entry and entry.domain == DOMAIN and not is_area_entry(entry) and not is_wu_entry(entry):
                zones[entry.entry_id] = entry
    if len(zones) != 1:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="delete_zone_needs_target")
    return next(iter(zones.values()))


def _resolve_controller(hass: HomeAssistant, call: ServiceCall) -> ZoneFlowController:
    """Resolve which zone's controller a domain-level service call targets.

    Before this existed, every one of these four services was registered
    fresh inside async_setup_entry -- once per zone -- and
    hass.services.async_register silently replaces a same-name registration,
    so with two or more zones loaded, calling e.g. zoneflow.test_pulse
    always ran whichever zone's config entry loaded LAST, regardless of
    intent. The four services are now registered exactly once (see
    async_setup_entry below); this function is what makes a specific call
    land on the right zone.

    With only one ZoneFlow zone configured, no target is required at all --
    the single zone is used automatically, so a single-zone install's
    existing automations/scripts keep working completely unchanged. With
    two or more zones, a target (a ZoneFlow device, or any entity that
    belongs to one) is required; an ambiguous or missing target is a hard,
    clearly-worded error rather than silently guessing -- silently picking
    a zone is exactly the bug this replaces.
    """
    controllers: dict[str, ZoneFlowController] = hass.data.get(DOMAIN, {})
    if len(controllers) == 1:
        return next(iter(controllers.values()))
    if not controllers:
        raise ServiceValidationError("No ZoneFlow zones are set up.")

    device_ids: set[str] = set(call.data.get(ATTR_DEVICE_ID) or [])
    entity_ids: list[str] = call.data.get(ATTR_ENTITY_ID) or []

    if entity_ids:
        ent_reg = er.async_get(hass)
        for entity_id in entity_ids:
            entity_entry = ent_reg.async_get(entity_id)
            if entity_entry and entity_entry.device_id:
                device_ids.add(entity_entry.device_id)

    if not device_ids:
        raise ServiceValidationError(
            "Multiple ZoneFlow zones are configured. Target one zone's device "
            "(or one of its entities, e.g. a number/sensor/button that "
            "belongs to it) when calling this service."
        )

    dev_reg = dr.async_get(hass)
    matched_entry_ids: set[str] = set()
    for device_id in device_ids:
        device = dev_reg.async_get(device_id)
        if device is None:
            continue
        matched_entry_ids.update(entry_id for entry_id in device.config_entries if entry_id in controllers)

    if not matched_entry_ids:
        raise ServiceValidationError("The given target doesn't match any ZoneFlow zone.")
    if len(matched_entry_ids) > 1:
        raise ServiceValidationError("The given target matches more than one ZoneFlow zone -- target exactly one.")

    return controllers[next(iter(matched_entry_ids))]


def _controller_of_device(hass: HomeAssistant, device_id: str) -> ZoneFlowController:
    controller = plant_api.controller_for_device(hass, device_id)
    if controller is None:
        raise ServiceValidationError("The given source doesn't match any ZoneFlow zone.")
    return controller


def is_wu_entry(entry: ConfigEntry) -> bool:
    """The shared Weather Underground rain entry (wu.py), not a zone."""
    return entry.data.get(CONF_ENTRY_TYPE) == ENTRY_TYPE_WU


WU_PLATFORMS = [Platform.SENSOR]
AREA_PLATFORMS = [Platform.SWITCH, Platform.BUTTON, Platform.SENSOR]


def is_area_entry(entry: ConfigEntry) -> bool:
    """An area (area.py), not a zone."""
    return entry.data.get(CONF_ENTRY_TYPE) == ENTRY_TYPE_AREA


def _entry_area_id(hass: HomeAssistant, entry: ConfigEntry) -> str | None:
    """The area a zone entry is in (a crop is in its greenhouse's)."""
    merged = {**entry.data, **entry.options}
    parent_id = merged.get(CONF_PARENT_ZONE)
    if parent_id:
        parent = hass.config_entries.async_get_entry(parent_id)
        if parent is not None:
            merged = {**parent.data, **parent.options}
    return merged.get(CONF_AREA_ID) or None


def _area_zone_entries(hass: HomeAssistant, area_id: str) -> list[ConfigEntry]:
    return [
        e for e in hass.config_entries.async_entries(DOMAIN)
        if not is_wu_entry(e) and not is_area_entry(e) and _entry_area_id(hass, e) == area_id
    ]


AREA_WAIT_SECONDS = 10


def _area_ready(hass: HomeAssistant, area_id: str) -> asyncio.Event:
    """Set once the area's controller exists (or it will never load)."""
    return hass.data.setdefault(AREA_READY_KEY, {}).setdefault(area_id, asyncio.Event())


async def _wait_for_area(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Config entries are set up side by side, so a zone can start before its
    area. A zone that has an area waits for it (briefly), so it starts with the
    area's sensors instead of being restarted when the area appears."""
    area_id = _entry_area_id(hass, entry)
    area_entry = hass.config_entries.async_get_entry(area_id) if area_id else None
    if (
        area_entry is None
        or area_entry.disabled_by is not None
        or area_id in hass.data.get(AREA_DATA_KEY, {})
        or area_entry.state not in (ConfigEntryState.NOT_LOADED, ConfigEntryState.SETUP_IN_PROGRESS)
    ):
        return
    try:
        await asyncio.wait_for(_area_ready(hass, area_id).wait(), AREA_WAIT_SECONDS)
    except asyncio.TimeoutError:
        _LOGGER.warning("%s: its area did not load in time; the zone starts and picks it up when it does", entry.title)


async def _async_setup_area(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    area = AreaController(hass, entry)
    await area.async_setup()
    hass.data.setdefault(AREA_DATA_KEY, {})[entry.entry_id] = area
    _area_ready(hass, entry.entry_id).set()
    await hass.config_entries.async_forward_entry_setups(entry, AREA_PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    # Zones that loaded before their area read none of its sensors: start them
    # again so they listen to the area's. A paused area pauses its zones.
    for zone in _area_zone_entries(hass, entry.entry_id):
        controller = hass.data.get(DOMAIN, {}).get(zone.entry_id)
        if controller is None:
            continue
        if not controller.had_area_at_setup:
            await hass.config_entries.async_reload(zone.entry_id)
        elif area.paused:
            await controller.on_area_paused()
    return True


async def _async_setup_wu(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    from .wu import WURainSource

    source = WURainSource(hass, entry)
    hass.data[WU_DATA_KEY] = source
    await source.async_setup()
    await hass.config_entries.async_forward_entry_setups(entry, WU_PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    # The zones that use it start reading its rain now (their rain sensors
    # and status).
    for controller in hass.data.get(DOMAIN, {}).values():
        if controller.uses_wu:
            controller.on_wu_rain()
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if is_wu_entry(entry):
        return await _async_setup_wu(hass, entry)
    if is_area_entry(entry):
        return await _async_setup_area(hass, entry)
    hass.data.setdefault(DOMAIN, {})
    notification_actions.async_register(hass)
    await _wait_for_area(hass, entry)
    controller = ZoneFlowController(hass, entry)
    hass.data[DOMAIN][entry.entry_id] = controller
    await controller.async_setup()

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await controller.async_method_changed()  # the sliders exist now (1.8: the wetted share)
    # Hide what this zone doesn't use (see visibility.py).
    await visibility.async_apply(hass, entry, controller)
    # The zone's plant: its record and history (plants.py).
    controller.plants = plants_module.ZonePlants(controller, await plants_module.async_get_book(hass))
    await controller.plants.async_start()
    _link_crop_devices(hass)
    # A greenhouse's card lists its crops: tell it about this one.
    if (parent := hass.data[DOMAIN].get(controller.parent_entry_id or "")) is not None:
        parent._notify_status()
    summary.async_setup(hass)
    await frontend.async_register(hass)

    # Register the domain services exactly once, the first time any zone
    # sets up -- not once per zone (see _resolve_controller's docstring for
    # why that was a real bug). async_unload_entry only removes them once
    # the LAST zone unloads, so has_service correctly reflects "at least one
    # zone is currently loaded" the whole time.
    if not hass.services.has_service(DOMAIN, SERVICE_RUN_DEEP_SOAK):

        async def _handle_run_deep_soak(call: ServiceCall) -> None:
            await _resolve_controller(hass, call).run_deep_soak_now()

        async def _handle_run_routine(call: ServiceCall) -> None:
            # manual=True feeds the self-tuning "early" signal, same as the
            # button -- a service call is just as much a deliberate human
            # decision as pressing the button.
            await _resolve_controller(hass, call).run_routine_now()

        async def _handle_reset_lock(call: ServiceCall) -> None:
            await _resolve_controller(hass, call).reset_lock()

        async def _handle_snooze_today(call: ServiceCall) -> None:
            await _resolve_controller(hass, call).snooze_today()

        async def _handle_test_pulse(call: ServiceCall) -> None:
            # Deliberately bypasses every schedule/dry-down/rain gate — this
            # exists ONLY so you can bench-test the valve/pump wiring and the
            # low-pump-power audit path before trusting the 05:00/05:30
            # schedule unattended. It still respects the abort watchdogs
            # (power loss etc).
            await _resolve_controller(hass, call).test_pulse(call.data["seconds"])

        hass.services.async_register(DOMAIN, SERVICE_RUN_DEEP_SOAK, _handle_run_deep_soak, schema=ZONE_TARGET_SCHEMA)
        hass.services.async_register(DOMAIN, SERVICE_RUN_ROUTINE, _handle_run_routine, schema=ZONE_TARGET_SCHEMA)
        hass.services.async_register(DOMAIN, SERVICE_RESET_LOCK, _handle_reset_lock, schema=ZONE_TARGET_SCHEMA)
        hass.services.async_register(DOMAIN, SERVICE_TEST_PULSE, _handle_test_pulse, schema=TEST_PULSE_SCHEMA)
        hass.services.async_register(DOMAIN, SERVICE_SNOOZE_TODAY, _handle_snooze_today, schema=ZONE_TARGET_SCHEMA)

        async def _handle_add_rain(call: ServiceCall) -> None:
            controller = _resolve_controller(hass, call)
            amount_mm = units.to_metric("manual_rain_mm", call.data["amount"], controller.imperial)
            when = call.data.get("when")
            when_ts = None
            if when is not None:
                when_ts = dt_util.as_utc(when).timestamp()
            await controller.add_manual_rain(amount_mm, when_ts)

        hass.services.async_register(DOMAIN, SERVICE_ADD_RAIN, _handle_add_rain, schema=ADD_RAIN_SCHEMA)

        async def _handle_create_area(call: ServiceCall) -> None:
            # A new area, named; with a zone targeted, that zone moves into it
            # and the area starts with the zone's sensors.
            name = " ".join(call.data["name"].split())
            if not name:
                raise ServiceValidationError(translation_domain=DOMAIN, translation_key="area_name_required")
            if any(a.name.casefold() == name.casefold() for a in area_module.areas(hass)):
                raise ServiceValidationError(translation_domain=DOMAIN, translation_key="area_name_exists")
            zone = _resolve_controller(hass, call) if (
                call.data.get(ATTR_DEVICE_ID) or call.data.get(ATTR_ENTITY_ID)
            ) else None
            if zone is not None and zone.run_in_progress:
                raise ServiceValidationError(translation_domain=DOMAIN, translation_key="zone_busy")  # moving a zone reloads it
            data = {"name": name, **(location.area_defaults(zone) if zone is not None else {})}
            result = await hass.config_entries.flow.async_init(
                DOMAIN, context={"source": "area_create"}, data=data
            )
            created = result.get("result") if result.get("type") == "create_entry" else None
            if created is None:
                raise ServiceValidationError(translation_domain=DOMAIN, translation_key="area_name_exists")
            if zone is not None:
                await location.async_set(hass, zone.entry, location.AREA_PREFIX + created.entry_id)

        hass.services.async_register(DOMAIN, SERVICE_CREATE_AREA, _handle_create_area, schema=CREATE_AREA_SCHEMA)

        async def _handle_add_plant(call: ServiceCall) -> None:
            zone = _resolve_controller(hass, call)
            await plant_actions.add_plant(
                hass, zone.entry.entry_id, call.data["name"], call.data.get("plant_type"), call.data.get("old_main"),
                call.data.get("ready_days"), _date_ts(call.data.get("planted")),
            )

        async def _handle_set_plant_ready(call: ServiceCall) -> None:
            await plant_actions.set_plant_ready(
                hass, call.data["plant_id"], call.data.get("ready_days"), _date_ts(call.data.get("planted"))
            )

        async def _handle_move_plant(call: ServiceCall) -> None:
            zone = _resolve_controller(hass, call)  # the zone it goes to
            await plant_actions.move_plant(
                hass, call.data["plant_id"], zone.entry.entry_id, call.data.get("old_main"), call.data["use_plant_settings"]
            )

        async def _handle_rename_plant(call: ServiceCall) -> None:
            await plant_actions.rename_plant(hass, call.data["plant_id"], call.data["name"])

        async def _handle_remove_plant(call: ServiceCall) -> None:
            await plant_actions.remove_plant(hass, call.data["plant_id"])

        async def _handle_set_main_plant(call: ServiceCall) -> None:
            await plant_actions.set_main(hass, call.data["plant_id"], call.data["use_plant_settings"])

        async def _handle_add_plant_note(call: ServiceCall) -> None:
            await plant_actions.add_note(hass, call.data["plant_id"], call.data["text"])

        async def _handle_water_now(call: ServiceCall) -> None:
            await _resolve_controller(hass, call).water_now(call.data["minutes"])

        async def _handle_calibrate_flow(call: ServiceCall) -> None:
            await calibration.calibrate_from_volume(
                _resolve_controller(hass, call), call.data["volume"], call.data["area"], call.data["minutes"]
            )

        hass.services.async_register(DOMAIN, SERVICE_WATER_NOW, _handle_water_now, schema=WATER_NOW_SCHEMA)

        async def _handle_set_schedule(call: ServiceCall) -> None:
            """When the zone's routine watering and deep soak start: a clock
            time, or sunrise/sunset with an offset. The same settings as
            Configure > Settings; the zone reloads to use them."""
            if call.data.get(ATTR_DEVICE_ID) or call.data.get(ATTR_ENTITY_ID):
                # A named zone is that zone, never "the only one that is loaded"
                # (a zone that is reloading, or failed to set up, is not loaded).
                controller = hass.data.get(DOMAIN, {}).get(_zone_entry_for_target(hass, call).entry_id)
                if controller is None:
                    raise ServiceValidationError(translation_domain=DOMAIN, translation_key="zone_busy")
            else:
                controller = _resolve_controller(hass, call)
            if controller.store.state.lock_on or controller._runs or controller._service_active:
                # Saving reloads the zone, which would stop the watering in progress.
                raise ServiceValidationError(translation_domain=DOMAIN, translation_key="zone_busy")
            fields = {
                "routine_time": CONF_ROUTINE_TIME,
                "deep_soak_time": CONF_DEEP_SOAK_TIME,
                "routine_sun_mode": CONF_ROUTINE_SUN_MODE,
                "routine_sun_offset_minutes": CONF_ROUTINE_SUN_OFFSET_MINUTES,
                "deep_soak_sun_mode": CONF_DEEP_SOAK_SUN_MODE,
                "deep_soak_sun_offset_minutes": CONF_DEEP_SOAK_SUN_OFFSET_MINUTES,
            }
            changes = {}
            for field, key in fields.items():
                if field not in call.data:
                    continue
                value = call.data[field]
                changes[key] = value.strftime("%H:%M:%S") if field.endswith("_time") else value
            if not changes:
                return
            entry = controller.entry
            current = {
                CONF_ROUTINE_SUN_MODE: controller.routine_sun_mode,
                CONF_ROUTINE_SUN_OFFSET_MINUTES: controller.routine_sun_offset_minutes,
                CONF_DEEP_SOAK_SUN_MODE: controller.deep_soak_sun_mode,
                CONF_DEEP_SOAK_SUN_OFFSET_MINUTES: controller.deep_soak_sun_offset_minutes,
                CONF_ROUTINE_TIME: controller.routine_time.strftime("%H:%M:%S"),
                CONF_DEEP_SOAK_TIME: controller.deep_soak_time.strftime("%H:%M:%S"),
            }
            if all(current[key] == value for key, value in changes.items()):
                return  # nothing changed: no reload
            hass.config_entries.async_update_entry(entry, options={**entry.options, **changes})

        async def _handle_delete_zone(call: ServiceCall) -> None:
            """Deletes a zone, with its history and plants, as Delete does on
            its device page. Needs the zone named (never guessed), even when
            it is the only one."""
            await hass.config_entries.async_remove(_zone_entry_for_target(hass, call).entry_id)

        # Both change or remove a zone's configuration, which is administrators' work
        # (an automation, which has no user, may still call them).
        async_register_admin_service(hass, DOMAIN, SERVICE_SET_SCHEDULE, _handle_set_schedule, SET_SCHEDULE_SCHEMA)
        async_register_admin_service(hass, DOMAIN, SERVICE_DELETE_ZONE, _handle_delete_zone, ZONE_TARGET_SCHEMA)
        hass.services.async_register(DOMAIN, SERVICE_CALIBRATE_FLOW, _handle_calibrate_flow, schema=CALIBRATE_FLOW_SCHEMA)

        async def _handle_save_preset(call: ServiceCall) -> None:
            await presets.save_preset(hass, _resolve_controller(hass, call), call.data["name"])

        async def _handle_copy_settings(call: ServiceCall) -> None:
            source = None
            if call.data.get("source_device_id"):
                source = _controller_of_device(hass, call.data["source_device_id"])
            await presets.copy_settings(hass, _resolve_controller(hass, call), source, call.data.get("preset"))

        async def _handle_delete_preset(call: ServiceCall) -> None:
            await presets.delete_preset(hass, call.data["name"])

        hass.services.async_register(DOMAIN, SERVICE_SAVE_PRESET, _handle_save_preset, schema=SAVE_PRESET_SCHEMA)
        hass.services.async_register(DOMAIN, SERVICE_COPY_SETTINGS, _handle_copy_settings, schema=COPY_SETTINGS_SCHEMA)
        hass.services.async_register(DOMAIN, SERVICE_DELETE_PRESET, _handle_delete_preset, schema=DELETE_PRESET_SCHEMA)
        hass.services.async_register(DOMAIN, SERVICE_ADD_PLANT, _handle_add_plant, schema=ADD_PLANT_SCHEMA)
        hass.services.async_register(DOMAIN, SERVICE_SET_PLANT_READY, _handle_set_plant_ready, schema=SET_PLANT_READY_SCHEMA)
        hass.services.async_register(DOMAIN, SERVICE_MOVE_PLANT, _handle_move_plant, schema=MOVE_PLANT_SCHEMA)
        hass.services.async_register(DOMAIN, SERVICE_REMOVE_PLANT, _handle_remove_plant, schema=PLANT_ID_SCHEMA)
        hass.services.async_register(DOMAIN, SERVICE_RENAME_PLANT, _handle_rename_plant, schema=RENAME_PLANT_SCHEMA)
        hass.services.async_register(DOMAIN, SERVICE_SET_MAIN_PLANT, _handle_set_main_plant, schema=SET_MAIN_PLANT_SCHEMA)
        hass.services.async_register(DOMAIN, SERVICE_ADD_PLANT_NOTE, _handle_add_plant_note, schema=PLANT_NOTE_SCHEMA)

        async def _handle_send_weekly_summary(call: ServiceCall) -> None:
            # Now, to every phone with a zone that has a weekly summary set --
            # a preview; the weekly counts carry on until the real one.
            if not summary.has_recipients(hass):
                raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_weekly_summary")
            if not await summary.async_send(hass, day=None, reset=False):
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key="summary_send_failed")

        hass.services.async_register(DOMAIN, SERVICE_SEND_WEEKLY_SUMMARY, _handle_send_weekly_summary)

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    if is_area_entry(entry):
        # The area's sensors changed: its zones read them again.
        zones = [z for z in _area_zone_entries(hass, entry.entry_id) if z.state is ConfigEntryState.LOADED]
        await hass.config_entries.async_reload(entry.entry_id)
        for zone in zones:
            await hass.config_entries.async_reload(zone.entry_id)
        return
    await hass.config_entries.async_reload(entry.entry_id)
    # A greenhouse's crops read its sensors: they follow its changes.
    for crop in _crop_entries(hass, entry.entry_id):
        if crop.state is ConfigEntryState.LOADED:
            await hass.config_entries.async_reload(crop.entry_id)


def _crop_entries(hass: HomeAssistant, parent_id: str) -> list[ConfigEntry]:
    return [
        e for e in hass.config_entries.async_entries(DOMAIN)
        if {**e.data, **e.options}.get(CONF_PARENT_ZONE) == parent_id
    ]


@callback
def _link_crop_devices(hass: HomeAssistant) -> None:
    """Settings -> Devices shows each crop "connected via" its greenhouse."""
    registry = dr.async_get(hass)
    for entry in hass.config_entries.async_entries(DOMAIN):
        parent_id = {**entry.data, **entry.options}.get(CONF_PARENT_ZONE)
        device = zone_device(registry, entry.entry_id)
        if device is None:
            continue
        parent = zone_device(registry, parent_id) if parent_id else None
        wanted = parent.id if parent is not None else None
        if device.via_device_id != wanted:
            registry.async_update_device(device.id, via_device_id=wanted)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if is_area_entry(entry):
        unloaded = await hass.config_entries.async_unload_platforms(entry, AREA_PLATFORMS)
        if unloaded:
            hass.data.get(AREA_DATA_KEY, {}).pop(entry.entry_id, None)
            hass.data.get(AREA_READY_KEY, {}).pop(entry.entry_id, None)
        return unloaded
    if is_wu_entry(entry):
        unloaded = await hass.config_entries.async_unload_platforms(entry, WU_PLATFORMS)
        if unloaded:
            source = hass.data.pop(WU_DATA_KEY, None)
            if source is not None:
                await source.async_unload()
        return unloaded
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded and entry.disabled_by is not None:
        issues.async_remove(hass, entry.entry_id)  # a disabled zone has nothing to fix
    if unloaded:
        # Still listed while it unloads, so a master valve closed for safety during that can keep
        # its "closed until Reset Lock" latch on this zone (1.8.3).
        controller: ZoneFlowController = hass.data[DOMAIN][entry.entry_id]
        try:
            await controller.async_unload()
        finally:
            hass.data[DOMAIN].pop(entry.entry_id, None)
        if not hass.data[DOMAIN]:
            for service in (
                SERVICE_RUN_DEEP_SOAK,
                SERVICE_RUN_ROUTINE,
                SERVICE_RESET_LOCK,
                SERVICE_TEST_PULSE,
                SERVICE_SNOOZE_TODAY,
                SERVICE_SEND_WEEKLY_SUMMARY,
                SERVICE_ADD_RAIN,
                SERVICE_CREATE_AREA,
                SERVICE_ADD_PLANT,
                SERVICE_MOVE_PLANT,
                SERVICE_REMOVE_PLANT,
                SERVICE_SET_MAIN_PLANT,
                SERVICE_RENAME_PLANT,
                SERVICE_ADD_PLANT_NOTE,
                SERVICE_SET_PLANT_READY,
                SERVICE_SAVE_PRESET,
                SERVICE_WATER_NOW,
                SERVICE_SET_SCHEDULE,
                SERVICE_DELETE_ZONE,
                SERVICE_CALIBRATE_FLOW,
                SERVICE_COPY_SETTINGS,
                SERVICE_DELETE_PRESET,
            ):
                hass.services.async_remove(DOMAIN, service)
            summary.async_teardown(hass)
            notification_actions.async_unregister(hass)
    return unloaded


def _release_crops(hass: HomeAssistant, greenhouse: ConfigEntry) -> None:
    """A greenhouse was deleted: its crops keep working on their own, with a
    copy of its inside sensors, and a note in Repairs (until the next
    restart)."""
    source = {**greenhouse.data, **greenhouse.options}
    for crop in _crop_entries(hass, greenhouse.entry_id):
        options = {key: value for key, value in crop.options.items() if key != CONF_PARENT_ZONE}
        for key in CROP_INHERITED_KEYS:
            if source.get(key):
                options[key] = source[key]
        data = {key: value for key, value in crop.data.items() if key != CONF_PARENT_ZONE}
        hass.config_entries.async_update_entry(crop, data=data, options=options)
        ir.async_create_issue(
            hass,
            DOMAIN,
            f"{crop.entry_id}_greenhouse_removed",
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="greenhouse_removed",
            translation_placeholders={"zone": crop.title, "greenhouse": greenhouse.title},
        )


async def _release_area_zones(hass: HomeAssistant, area: ConfigEntry) -> None:
    """An area was deleted: its zones keep working on their own, with a copy
    of the sensors they were getting from it, and a note in Repairs (until the
    next restart)."""
    source = {**area.data, **area.options}
    for zone in hass.config_entries.async_entries(DOMAIN):
        if is_wu_entry(zone) or is_area_entry(zone):
            continue
        merged = {**zone.data, **zone.options}
        if merged.get(CONF_AREA_ID) != area.entry_id:
            continue
        options = {key: value for key, value in zone.options.items() if key != CONF_AREA_ID}
        data = {key: value for key, value in zone.data.items() if key != CONF_AREA_ID}
        for key in AREA_SHARED_KEYS:
            if source.get(key) and not merged.get(key):
                options[key] = source[key]
        controller = hass.data.get(DOMAIN, {}).get(zone.entry_id)
        if source.get("rain_counter_entity") and not merged.get("rain_counter_entity"):
            options[CONF_RAIN_SOURCE] = source.get(CONF_RAIN_SOURCE)
            # The gauge's tip size goes with it, as the zone's own slider.
            number = controller.numbers.get("rain_mm_per_tip") if controller is not None else None
            if number is not None and source.get(CONF_AREA_MM_PER_TIP):
                await number.async_set_metric_value(float(source[CONF_AREA_MM_PER_TIP]))
        hass.config_entries.async_update_entry(zone, data=data, options=options)
        ir.async_create_issue(
            hass,
            DOMAIN,
            f"{zone.entry_id}_area_removed",
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="area_removed",
            translation_placeholders={"zone": zone.title, "area": area.title},
        )


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """A zone was deleted: clear its Repairs issues. The last one also takes
    the dashboard card's loader away (frontend.py)."""
    if is_area_entry(entry):
        await _release_area_zones(hass, entry)
        from homeassistant.helpers.storage import Store

        await Store(hass, 1, f"{DOMAIN}_area_{entry.entry_id}").async_remove()  # its Pause and Snooze record
        return
    if is_wu_entry(entry):
        from .wu import ISSUE_NO_DATA

        ir.async_delete_issue(hass, DOMAIN, ISSUE_NO_DATA)
        # The zones that borrowed its rain go back to a plain zone: manual
        # rain is offered again (it stays hidden while "use Weather
        # Underground" is on).
        for zone in hass.config_entries.async_entries(DOMAIN):
            if not is_wu_entry(zone) and not is_area_entry(zone) and zone.options.get(CONF_USE_WU, zone.data.get(CONF_USE_WU)):
                hass.config_entries.async_update_entry(zone, options={**zone.options, CONF_USE_WU: False})
        return
    issues.async_remove(hass, entry.entry_id)
    book = await plants_module.async_get_book(hass)
    book.archive_zone(entry.entry_id)  # its plants stay on record
    await book.async_flush()
    _release_crops(hass, entry)
    if entry.data.get(CONF_ZONE_TYPE, "outdoor") != "outdoor":
        await greenhouse_module.async_release_devices(hass, entry)
    others = [
        e for e in hass.config_entries.async_entries(DOMAIN)
        if e.entry_id != entry.entry_id and not is_wu_entry(e) and not is_area_entry(e)
    ]
    if not others:
        await frontend.async_remove_loader(hass)
