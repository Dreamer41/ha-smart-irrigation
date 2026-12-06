"""Upgrading from 1.8.2 to 1.8.3. The 1.8.2 file has no `high_flow_latch`: the zone loads not latched and
waters as before. Its dense rain samples (a tip every few seconds for two weeks) load with the same
windows, and are thinned the next time a sample is recorded."""
from dataclasses import asdict

import pytest
from homeassistant.util import dt as dt_util

from custom_components.zoneflow.const import DOMAIN, STORAGE_VERSION
from custom_components.zoneflow.state_store import IrrigationState

from .test_smoke_setup import OUTDOOR_TEMP, PUMP, RAIN_COUNTER, VALVE, make_entry


async def _boot(hass, hass_storage, tmp_path, drop=(), **saved):
    entry = make_entry(hass, csv_path=str(tmp_path / "u.csv"))
    old = asdict(IrrigationState())
    for key in drop:
        old.pop(key)  # a field 1.8.2 did not know
    old.update(saved)
    hass_storage[f"{DOMAIN}_{entry.entry_id}"] = {"version": STORAGE_VERSION, "key": f"{DOMAIN}_{entry.entry_id}", "data": old}
    for entity, value in ((PUMP, "999"), (RAIN_COUNTER, "10"), (OUTDOOR_TEMP, "25")):
        hass.states.async_set(entity, value)
    hass.states.async_set(VALVE, "off")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return hass.data[DOMAIN][entry.entry_id]


@pytest.mark.asyncio
async def test_a_1_8_2_file_without_the_latch_loads_not_latched(hass, fake_valve_services, hass_storage, tmp_path):
    zone = await _boot(hass, hass_storage, tmp_path, drop=("high_flow_latch",), demand_model="et_curve")
    assert zone.store.state.high_flow_latch is False
    assert zone.store.state.demand_model == "et_curve"
    assert zone.status()["text"]


@pytest.mark.asyncio
async def test_dense_saved_rain_samples_load_with_the_same_windows_and_are_thinned_later(hass, fake_valve_services, hass_storage, tmp_path):
    now = dt_util.utcnow().timestamp()
    n = 20000
    samples = [[now - 14 * 86400 + i * (14 * 86400 / n), i * 0.01] for i in range(n)]
    zone = await _boot(hass, hass_storage, tmp_path, drop=("high_flow_latch",), rain_samples=samples)
    windows = zone.rain_windows()
    assert windows["24h"] == pytest.approx(0.01 * n / 14, rel=0.05)
    assert len(zone.store.state.rain_samples) == n  # loading changes nothing
    tracker = zone.store.state.rain_tracker()
    tracker.record(now, n * 0.01 + 0.3)
    assert len(tracker.samples) < n / 3
    assert 0.3 <= tracker.window_sum_mm(15, now) <= 0.6  # the new rain plus the dense readings of the last minutes
