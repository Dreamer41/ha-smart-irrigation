"""1.8.3 (valve-safety hunt VS-2 to VS-5): a close that is accepted but not obeyed is not a finished
pulse; the stuck-valve watchdog never waits for ever on one device, checks that the valve closed and
tries again; Reset Lock stops a run that is going instead of leaving its valve running unlocked."""
from __future__ import annotations

import asyncio

import pytest

from custom_components.zoneflow import master_valve, zone_valve
from custom_components.zoneflow.const import VALVE_STUCK_MAX_RETRIES

from .test_master_valve import MASTER, _master_zone
from .test_scenarios_cycles import _history, _zone
from .test_smoke_setup import VALVE


@pytest.mark.asyncio
async def test_a_close_that_is_not_obeyed_is_an_error_not_a_completed_run(hass, fake_valve_services, monkeypatch, tmp_path):
    controller, clock, events = await _zone(hass, monkeypatch, tmp_path)
    _history(controller, last_routine_days_ago=4, peaks=(30.5, 30.5, 30.5))

    async def ignore_off(call):
        return None  # the device acknowledges the command but does not close

    hass.services.async_register("switch", "turn_off", ignore_off)
    monkeypatch.setattr(controller, "_valve_confirmed_closed", lambda *a, **k: _false())
    await controller.run_routine_irrigation()
    await hass.async_block_till_done()
    assert "Routine Irrigation Completed" not in events
    assert any("Error" in e for e in events)
    assert controller.store.state.lock_on is True  # kept: the watchdogs stay in charge of a valve that may be open


async def _false():
    return False


@pytest.mark.asyncio
async def test_a_valve_that_closes_normally_still_completes(hass, fake_valve_services, monkeypatch, tmp_path):
    controller, clock, events = await _zone(hass, monkeypatch, tmp_path)
    _history(controller, last_routine_days_ago=4, peaks=(30.5, 30.5, 30.5))
    await controller.run_routine_irrigation()
    await hass.async_block_till_done()
    assert "Routine Irrigation Completed" in events and controller.store.state.lock_on is False


@pytest.mark.asyncio
async def test_the_watchdog_closes_the_master_and_alerts_although_the_zone_valve_hangs(hass, fake_valve_services, monkeypatch, tmp_path):
    controller, clock, events = await _master_zone(hass, monkeypatch, tmp_path)
    master = master_valve.get(hass, MASTER)
    await master.async_acquire(controller)
    hass.states.async_set(VALVE, "on")
    await hass.async_block_till_done()
    monkeypatch.setattr(zone_valve, "DEVICE_CALL_TIMEOUT_SECONDS", 0.5)

    async def hang(call):
        ids = call.data["entity_id"]
        for e in [ids] if isinstance(ids, str) else ids:
            if e == VALVE:
                await asyncio.sleep(3600)  # the valve's integration never answers
            hass.states.async_set(e, "off")

    hass.services.async_register("switch", "turn_off", hang)
    monkeypatch.setattr(controller, "_valve_confirmed_closed", lambda *a, **k: _false())
    await asyncio.wait_for(controller._fire_valve_stuck(), 10)
    assert hass.states.get(MASTER).state == "off"
    assert "Valve Stuck Watchdog: Still Open" in events and "Valve Stuck Watchdog Fired" not in events


@pytest.mark.asyncio
async def test_the_watchdog_tries_again_while_the_valve_stays_open_and_says_so_once_it_closed(hass, fake_valve_services, monkeypatch, tmp_path):
    controller, clock, events = await _zone(hass, monkeypatch, tmp_path)
    hass.states.async_set(VALVE, "on")
    answers = iter([False, True])
    monkeypatch.setattr(controller, "_valve_confirmed_closed", lambda *a, **k: _answer(next(answers)))
    await controller._fire_valve_stuck()
    assert controller._valve_stuck_retries == 1 and controller._valve_stuck_cancel is not None  # armed again
    assert events[-1] == "Valve Stuck Watchdog: Still Open"
    await controller._fire_valve_stuck()
    assert events[-1] == "Valve Stuck Watchdog Fired"
    controller._valve_stuck_cancel and controller._valve_stuck_cancel()


async def _answer(value):
    return value


@pytest.mark.asyncio
async def test_the_watchdog_gives_up_retrying_after_a_few_times(hass, fake_valve_services, monkeypatch, tmp_path):
    controller, clock, events = await _zone(hass, monkeypatch, tmp_path)
    hass.states.async_set(VALVE, "on")
    monkeypatch.setattr(controller, "_valve_confirmed_closed", lambda *a, **k: _false())
    for _ in range(VALVE_STUCK_MAX_RETRIES + 2):
        await controller._fire_valve_stuck()
    assert controller._valve_stuck_retries == VALVE_STUCK_MAX_RETRIES
    controller._valve_stuck_cancel and controller._valve_stuck_cancel()


@pytest.mark.asyncio
async def test_reset_lock_stops_a_scheduled_run_and_closes_its_valve(hass, fake_valve_services, monkeypatch, tmp_path):
    controller, clock, events = await _zone(hass, monkeypatch, tmp_path)
    _history(controller, last_routine_days_ago=4, peaks=(30.5, 30.5, 30.5))
    seen = {}

    async def press(index):
        if index == 0:
            clock.pulse_real_seconds = 0.5

            async def do():
                await asyncio.sleep(0.1)
                await controller.reset_lock()
                seen["valve"] = hass.states.get(VALVE).state
                seen["lock"] = controller.store.state.lock_on
                seen["running"] = controller.run_in_progress

            hass.async_create_task(do())

    clock.on_pulse = press
    await controller.run_routine_irrigation()
    await hass.async_block_till_done()
    assert seen == {"valve": "off", "lock": False, "running": False}
    assert "Routine Irrigation Completed" not in events


@pytest.mark.asyncio
async def test_reset_lock_when_nothing_runs_still_clears_a_stuck_lock(hass, fake_valve_services, monkeypatch, tmp_path):
    controller, clock, events = await _zone(hass, monkeypatch, tmp_path)
    await controller._set_lock(True)
    await controller._set_abort(True)
    await controller.reset_lock()
    assert controller.store.state.lock_on is False and controller.store.state.abort_on is False
