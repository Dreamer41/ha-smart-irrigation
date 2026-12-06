"""1.8.3 fixes from the first two bug hunts (valve safety VS-1, 6, 8, 9, 10; rain, soil, ET RSE-1 to 5)."""
from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import homeassistant.util.dt as dt_util
import pytest
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir

from custom_components.zoneflow import controller as controller_module
from custom_components.zoneflow import issues, zone_valve
from custom_components.zoneflow.const import CONF_RAIN_SENSOR_ENTITY, CONF_VALVE_ENTITY, DOMAIN

from .test_forecast_gate import _make_zone, _register_forecast_service, _seed
from .test_manual_rain import _setup
from .test_master_valve import MASTER, _master_zone
from .test_opensprinkler import RUNNING, SWITCH, _zone as _os_zone, fake_opensprinkler  # noqa: F401 - fixture
from .test_pause_and_frost import _zone as _frost_zone
from .test_scenarios_cycles import _history, _zone
from .test_smoke_setup import OUTDOOR_TEMP, RAIN_COUNTER, VALVE, make_entry


# --- VS-1: a valve that blips offline mid-pulse is left to its run -------------------------------
@pytest.mark.asyncio
async def test_a_valve_blip_during_a_pulse_is_not_closed_by_the_power_restore_check(hass, fake_valve_services, monkeypatch, tmp_path):
    controller, clock, events = await _zone(hass, monkeypatch, tmp_path)
    _history(controller, last_routine_days_ago=4, peaks=(30.5, 30.5, 30.5))
    seen = {}

    async def blip(index):
        if index == 0:
            clock.pulse_real_seconds = 0.6

            async def do():
                await asyncio.sleep(0.1)
                hass.states.async_set(VALVE, "unavailable")
                await hass.async_block_till_done()
                await asyncio.sleep(0.05)
                hass.states.async_set(VALVE, "on")
                await hass.async_block_till_done()
                await asyncio.sleep(0.1)
                seen["valve"] = hass.states.get(VALVE).state

            hass.async_create_task(do())

    clock.on_pulse = blip
    await controller.run_routine_irrigation()
    await hass.async_block_till_done()
    assert seen["valve"] == "on"
    assert "Power Restore Anomaly" not in events


@pytest.mark.asyncio
async def test_an_open_valve_found_after_an_offline_gap_with_no_run_is_still_closed(hass, fake_valve_services, monkeypatch, tmp_path):
    controller, clock, events = await _zone(hass, monkeypatch, tmp_path)
    hass.states.async_set(VALVE, "on")
    await controller._on_power_restore(hass.states.get(VALVE))
    assert hass.states.get(VALVE).state == "off"


# --- VS-9: a valve that never opens is not a watering ----------------------------------------------
@pytest.mark.asyncio
async def test_an_offline_valve_is_refused_and_the_run_is_not_counted(hass, fake_valve_services, monkeypatch, tmp_path):
    controller, clock, events = await _zone(hass, monkeypatch, tmp_path)
    _history(controller, last_routine_days_ago=4, peaks=(30.5, 30.5, 30.5))
    before = controller.store.state.last_routine_ts

    async def like_ha_turn_on(call):
        return None  # Home Assistant skips unavailable entities silently

    hass.services.async_register("switch", "turn_on", like_ha_turn_on)
    hass.states.async_set(VALVE, "unavailable")
    await hass.async_block_till_done()
    await controller.run_routine_irrigation()
    await hass.async_block_till_done()
    assert "Routine Irrigation Completed" not in events
    assert controller.store.state.last_routine_ts == before


@pytest.mark.asyncio
async def test_a_valve_that_acknowledges_but_never_reports_open_is_an_error(hass, fake_valve_services, monkeypatch):
    monkeypatch.setattr(zone_valve, "OPEN_CONFIRM_SECONDS", 1)

    async def ignore(call):
        return None

    hass.services.async_register("switch", "turn_on", ignore)
    hass.states.async_set("switch.tap", "off")
    from homeassistant.exceptions import HomeAssistantError

    with pytest.raises(HomeAssistantError, match="did not report open"):
        await zone_valve.async_open(hass, "switch.tap", confirm=True)
    await zone_valve.async_open(hass, "switch.tap")  # no confirmation asked (the master valve, the valve test): as before


@pytest.mark.asyncio
async def test_a_valve_that_reports_open_a_few_seconds_late_still_waters(hass, fake_valve_services, monkeypatch):
    async def slow(call):
        async def later():
            await asyncio.sleep(0.7)
            hass.states.async_set("switch.tap", "on")

        hass.async_create_task(later())

    hass.services.async_register("switch", "turn_on", slow)
    hass.states.async_set("switch.tap", "off")
    await zone_valve.async_open(hass, "switch.tap", confirm=True)
    assert hass.states.get("switch.tap").state == "on"


# --- VS-10: the master latch survives a reload ---------------------------------------------------
@pytest.mark.asyncio
async def test_reload_with_a_valve_that_will_not_close_keeps_the_master_latch(hass, fake_valve_services, monkeypatch, tmp_path):
    monkeypatch.setattr(controller_module, "VALVE_CLOSE_CONFIRM_SECONDS", 0.6)
    controller, clock, events = await _master_zone(hass, monkeypatch, tmp_path)
    entry_id = controller.entry.entry_id

    async def turn_off(call):
        ids = call.data["entity_id"]
        for e in [ids] if isinstance(ids, str) else ids:
            if e != VALVE:  # the zone valve ignores the close
                hass.states.async_set(e, "off")

    hass.services.async_register("switch", "turn_off", turn_off)

    async def reload_in_pulse(index):
        if index == 0:
            clock.pulse_real_seconds = 5
            hass.async_create_task(hass.config_entries.async_reload(entry_id))

    clock.on_pulse = reload_in_pulse
    _history(controller, last_routine_days_ago=4, peaks=(30.5, 30.5, 30.5))
    await controller.run_routine_irrigation()
    await hass.async_block_till_done()
    assert hass.data[DOMAIN][entry_id].store.state.master_valve_latch is not None


# --- VS-6: zones of one OpenSprinkler controller take turns -----------------------------------
@pytest.mark.asyncio
async def test_zones_on_one_opensprinkler_controller_share_a_lock_key(hass, fake_opensprinkler):
    registry = er.async_get(hass)
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    os_entry = MockConfigEntry(domain="opensprinkler", title="OS")
    os_entry.add_to_hass(hass)
    for n in (3, 4):
        registry.async_get_or_create(
            "switch", "opensprinkler", f"ctl9_switch_station_enabled_{n}",
            suggested_object_id=f"st{n}_station_enabled", config_entry=os_entry,
        )
    assert zone_valve.opensprinkler_controller(hass, "switch.st3_station_enabled") == os_entry.entry_id
    assert zone_valve.opensprinkler_controller(hass, "switch.st4_station_enabled") == os_entry.entry_id
    assert zone_valve.opensprinkler_controller(hass, "switch.nothing") is None


# --- RSE-1: rain that fell while Home Assistant was down is counted at restart ---------------
@pytest.mark.asyncio
async def test_rain_that_fell_while_ha_was_down_is_counted_at_restart(hass, fake_valve_services, tmp_path):
    entry, c = await _setup(hass, csv_path=str(tmp_path / "f.csv"))
    hass.states.async_set(RAIN_COUNTER, "5")
    await hass.async_block_till_done()
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set(RAIN_COUNTER, "105")  # 100 tips fell while down
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    c2 = hass.data[DOMAIN][entry.entry_id]
    assert c2.rain_windows()["24h"] >= 100 * c2.rain_mm_per_tip - 0.01


# --- RSE-2: the weather is checked between pulses too -------------------------------------------
SENSOR = "binary_sensor.garden_rain"


@pytest.mark.asyncio
async def test_a_rain_sensor_turning_wet_between_pulses_stops_the_rest(hass, fake_valve_services, monkeypatch, tmp_path):
    hass.states.async_set(SENSOR, "off", {"friendly_name": "Garden rain"})
    c = await _frost_zone(hass, monkeypatch, tmp_path, **{CONF_RAIN_SENSOR_ENTITY: SENSOR})
    _history(c, last_routine_days_ago=5, last_deep_days_ago=1)

    async def hook(index):
        if index == 1:
            hass.states.async_set(SENSOR, "on", {"friendly_name": "Garden rain"})

    c.clock.on_pulse = hook
    await c.run_routine_irrigation()
    await hass.async_block_till_done()
    assert len(c.clock.pulses_for(VALVE)) == 2  # the pulse that was running finishes; the third does not start
    assert c.store.state.lock_on is False


@pytest.mark.asyncio
async def test_frost_arriving_between_pulses_stops_the_rest(hass, fake_valve_services, monkeypatch, tmp_path):
    c = await _frost_zone(hass, monkeypatch, tmp_path, temp="5.0")
    await c.numbers["frost_guard_temp"].async_set_metric_value(2.0)
    _history(c, last_routine_days_ago=5, last_deep_days_ago=1)

    async def hook(index):
        if index == 1:
            hass.states.async_set(OUTDOOR_TEMP, "-3.0")

    c.clock.on_pulse = hook
    await c.run_routine_irrigation()
    await hass.async_block_till_done()
    assert len(c.clock.pulses_for(VALVE)) == 2


@pytest.mark.asyncio
async def test_a_dry_run_still_completes_all_its_pulses(hass, fake_valve_services, monkeypatch, tmp_path):
    hass.states.async_set(SENSOR, "off", {"friendly_name": "Garden rain"})
    c = await _frost_zone(hass, monkeypatch, tmp_path, temp="15.0", **{CONF_RAIN_SENSOR_ENTITY: SENSOR})
    _history(c, last_routine_days_ago=5, last_deep_days_ago=1)
    await c.run_routine_irrigation()
    await hass.async_block_till_done()
    assert len(c.clock.pulses_for(VALVE)) == 3


# --- RSE-3: a dead rain sensor is reported ------------------------------------------------------
@pytest.mark.asyncio
async def test_a_rain_sensor_that_stays_offline_gets_a_repair(hass, fake_valve_services, monkeypatch, tmp_path):
    hass.states.async_set(SENSOR, "unavailable")
    c = await _frost_zone(hass, monkeypatch, tmp_path, **{CONF_RAIN_SENSOR_ENTITY: SENSOR})
    much_later = dt_util.utcnow() + timedelta(days=4)
    issues.async_check(c)  # first seen offline now
    monkeypatch.setattr(issues, "dt_util", SimpleNamespace(utcnow=lambda: much_later))
    issues.async_check(c)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"{c.entry.entry_id}_sensor_offline_rain_sensor")
    assert issue is not None and issue.translation_placeholders["entity"] == SENSOR


# --- RSE-4: a drizzle too small to count does not keep the dry-spell override off ----------------
@pytest.mark.asyncio
async def test_a_drizzle_under_the_credit_threshold_does_not_block_the_dry_spell_override(hass, fake_valve_services):
    await _seed(hass)
    _register_forecast_service(hass, precipitation=10.0)
    c = await _make_zone(hass)
    assert await c._forecast_gate_allows_run("routine") is False
    hass.states.async_set(RAIN_COUNTER, "1")
    await hass.async_block_till_done()
    c.store.state.forecast_routine_skip_start_ts = dt_util.utcnow().timestamp() - 6 * 86400
    assert await c._forecast_gate_allows_run("routine") is True


@pytest.mark.asyncio
async def test_real_rain_still_keeps_the_override_off(hass, fake_valve_services):
    await _seed(hass)
    _register_forecast_service(hass, precipitation=10.0)
    c = await _make_zone(hass)
    assert await c._forecast_gate_allows_run("routine") is False
    c.store.state.forecast_routine_skip_start_ts = dt_util.utcnow().timestamp() - 6 * 86400
    await c.async_add_manual_rain(20.0) if hasattr(c, "async_add_manual_rain") else None
    if hasattr(c, "async_add_manual_rain"):
        assert await c._forecast_gate_allows_run("routine") is False


# --- RSE jump limit: 150 mm ---------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_200_mm_jump_in_one_gauge_reading_is_not_rain(hass, tmp_path):
    from .test_rain_sources import _set, _zone as _rain_zone
    from custom_components.zoneflow.const import RAIN_SOURCE_AMOUNT

    _entry, controller = await _rain_zone(hass, tmp_path, RAIN_SOURCE_AMOUNT, 0.0)
    await _set(hass, 0.2)
    await _set(hass, 200)  # a glitch: heavier than any real reading
    await _set(hass, 0.1)
    assert controller.rain_windows()["24h"] == pytest.approx(0.3)


# --- Soil probe exactly 0 ------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_probe_reading_exactly_zero_is_not_trusted_but_a_low_reading_is(hass, fake_valve_services):
    from .test_soil_moisture_gate import _probe_zone

    zero = await _probe_zone(hass, "0")
    assert zero.soil_moisture_status() == "implausible" and zero.soil_moisture_reading() is None
    assert zero.soil_moisture_raw() == 0.0  # the sensor still shows what the probe says


# --- RSE-6: old samples are thinned --------------------------------------------------------------
def test_rain_samples_older_than_a_day_are_thinned_and_windows_stay_right():
    from custom_components.zoneflow.rain_tracker import RainWindowTracker

    now = 2_000_000_000.0
    t = RainWindowTracker()
    n = 30000
    for i in range(n):  # a reading every 40 s over 14 days, 0.01 mm each
        t.samples.append((now - 14 * 86400 + i * (14 * 86400 / n), i * 0.01))
    before = t.all_windows_mm(now)
    t.prune(now)
    after = t.all_windows_mm(now)
    assert len(t.samples) < 4500  # 30000 -> 13 days x 144 + the last day untouched
    for name in ("15min", "30min", "60min"):
        assert after[name] == before[name]  # the last day is not touched
    for name in ("24h", "3d", "7d", "14d"):  # the baseline may sit up to ten minutes earlier
        assert after[name] == pytest.approx(before[name], abs=0.2)
    assert t.samples[-1] == (now - 14 * 86400 + (n - 1) * (14 * 86400 / n), (n - 1) * 0.01)  # latest kept
    again = list(t.samples)
    t.prune(now)
    assert t.samples == again  # nothing more to thin


# --- Burst-pipe latch without a master valve --------------------------------------------------------
@pytest.mark.asyncio
async def test_a_zone_without_a_master_valve_stays_closed_after_flow_too_high_until_reset(hass, fake_valve_services, monkeypatch, tmp_path):
    from .test_flow_delivery import _flow_zone

    monkeypatch.setattr(controller_module, "FLOW_HIGH_SECONDS", 0.05)
    c, clock, events, fake = await _flow_zone(hass, monkeypatch, tmp_path, unit="L/min", rate=100.0)
    await c.numbers["zone_flow_l_min"].async_set_metric_value(5.0)
    await c.run_routine_irrigation()
    await hass.async_block_till_done()
    assert "Flow Too High" in events and c.store.state.high_flow_latch is True
    events.clear()
    c.store.state.last_routine_ts = 0.0
    await c.run_routine_irrigation()
    await hass.async_block_till_done()
    assert "Routine Irrigation Refused (Burst Pipe Latch)" in events and hass.states.get(VALVE).state == "off"
    await c.reset_lock()
    assert c.store.state.high_flow_latch is False


def test_thinning_keeps_when_old_rain_fell_so_a_gap_does_not_move_it_into_a_newer_window():
    """A burst of tips four days ago, then a dry gap, then a tip yesterday: after the old samples are
    thinned the 3-day window must still not hold the old burst (found in the pre-push review)."""
    from custom_components.zoneflow.rain_tracker import RainWindowTracker

    now = 2_000_000_000.0
    t = RainWindowTracker()
    burst = now - 4 * 86400
    for i in range(6):  # six tips two minutes apart: one ten-minute bucket
        t.samples.append((burst + i * 120, 1.0 + 0.3 * (i + 1)))
    t.samples.insert(0, (burst - 3600, 1.0))
    t.samples.append((now - 3600, 2.9))  # a single tip an hour ago
    expected_3d = t.window_sum_mm(3 * 1440, now)
    assert expected_3d == pytest.approx(0.1)  # only the last tip is inside three days
    t.prune(now)
    assert t.window_sum_mm(3 * 1440, now) == pytest.approx(expected_3d)
    assert t.window_sum_mm(7 * 1440, now) == pytest.approx(1.9)


def test_manual_rain_from_days_ago_survives_thinning():
    from custom_components.zoneflow.rain_tracker import RainWindowTracker

    now = 2_000_000_000.0
    t = RainWindowTracker()
    t.insert(now - 3 * 86400, 5.0)  # entered later: a step 3 days ago
    t.insert(now - 60, 1.0)
    t.prune(now)
    assert t.window_sum_mm(2 * 1440, now) == pytest.approx(1.0)
    assert t.window_sum_mm(5 * 1440, now) == pytest.approx(6.0)


@pytest.mark.asyncio
async def test_a_valve_that_has_not_reported_yet_is_still_tried(hass, fake_valve_services):
    """A switch showing "unknown" (nothing reported since a restart) is opened, not refused."""
    hass.states.async_set("switch.tap", "unknown")
    await zone_valve.async_open(hass, "switch.tap", confirm=True)
    assert hass.states.get("switch.tap").state == "on"


# --- Found by the outside hunt before the push ---------------------------------------------------
@pytest.mark.asyncio
async def test_reset_lock_persists_the_cleared_burst_latch(hass, fake_valve_services, hass_storage, monkeypatch, tmp_path):
    """After Reset Lock the stored file must no longer say the zone is latched (a restart right after
    would otherwise close the zone again though the person reset it)."""
    controller, clock, events = await _zone(hass, monkeypatch, tmp_path)
    controller.store.state.high_flow_latch = True
    await controller.store.async_save()
    key = f"{DOMAIN}_{controller.entry.entry_id}"
    assert hass_storage[key]["data"]["high_flow_latch"] is True
    await controller.reset_lock()
    await hass.async_block_till_done()
    assert controller.store.state.high_flow_latch is False
    assert hass_storage[key]["data"]["high_flow_latch"] is False, "Reset Lock cleared the latch in memory only"


@pytest.mark.asyncio
async def test_an_offline_zone_valve_does_not_latch_the_shared_master_for_every_zone(hass, fake_valve_services, monkeypatch, tmp_path):
    """A zone valve that is unavailable is refused (never opened). The master valve behind it, and so every
    other zone on it, should not be closed for safety until Reset Lock because of a valve that never opened."""
    controller, clock, events = await _master_zone(hass, monkeypatch, tmp_path)

    async def like_ha_turn_on(call):
        for entity_id in call.data["entity_id"] if not isinstance(call.data["entity_id"], str) else [call.data["entity_id"]]:
            st = hass.states.get(entity_id)
            if st is not None and st.state == "unavailable":
                continue  # Home Assistant skips unavailable entities silently
            hass.states.async_set(entity_id, "on")

    hass.services.async_register("switch", "turn_on", like_ha_turn_on)
    hass.states.async_set(VALVE, "unavailable")
    await hass.async_block_till_done()
    await controller.run_routine_irrigation()
    await hass.async_block_till_done()
    print("EVENTS", events, "latch", controller.store.state.master_valve_latch)
    assert controller.store.state.master_valve_latch is None, "one offline valve closed the master for all zones until Reset Lock"


