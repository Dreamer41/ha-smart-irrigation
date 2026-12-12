"""1.8: the FAO-56 demand model. The weekly target is the average daily ET0 x Kc over the
completed days since the last real watering, x 7, so a routine watering after a normal
interval gives the sum of those days' water use, less the rain credit as before."""
from __future__ import annotations

from datetime import timedelta

import homeassistant.util.dt as dt_util
import pytest

from custom_components.zoneflow import why
from custom_components.zoneflow.const import DEMAND_MODEL_ET, DEMAND_MODEL_FAO56, DEMAND_MODEL_OPTIONS, DEMAND_MODEL_TIERS, DOMAIN

from .test_smoke_setup import _seed_source_entities, make_entry


async def _zone(hass, model=DEMAND_MODEL_FAO56):
    await _seed_source_entities(hass)
    entry = make_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    c = hass.data[DOMAIN][entry.entry_id]
    c.store.state.demand_model = model
    return c


def _history(values_newest_first):
    today = dt_util.now().date()
    return [{"date": (today - timedelta(days=i + 1)).isoformat(), "et0": v, "sources": {}} for i, v in enumerate(values_newest_first)]


def _watered_days_ago(c, days: float):
    """Watered at noon, `days` calendar days back (the fraction is ignored)."""
    day = dt_util.now().date() - timedelta(days=int(days))
    c.store.state.last_routine_ts = (dt_util.start_of_local_day(day) + timedelta(hours=12)).timestamp()
    c.store.state.rain_window_base_ts = None
    c.store.state.rain_credit_marks = []


def test_fao56_is_a_choice():
    assert DEMAND_MODEL_OPTIONS == [DEMAND_MODEL_TIERS, DEMAND_MODEL_ET, DEMAND_MODEL_FAO56]


@pytest.mark.asyncio
async def test_the_weekly_target_is_the_average_since_the_last_watering_times_kc_times_seven(hass):
    c = await _zone(hass)
    c.store.state.et0_day_history = _history([6.0, 6.0, 6.0, 2.0, 2.0, 2.0, 2.0])
    _watered_days_ago(c, 3.2)  # the watering day and two full days since: 3 completed days
    kc = c.number("crop_coefficient")
    assert c.fao56_daily_demand_mm() == pytest.approx(6.0 * kc)
    assert c.et_weekly_target_mm() == pytest.approx(42.0 * kc)
    plan = c._routine_plan()
    scale = c.routine_target_scale()
    assert plan.target_weekly_mm == pytest.approx(42.0 * kc * scale)
    assert plan.interval_target_mm == pytest.approx(6.0 * kc * scale * plan.interval_days)


@pytest.mark.asyncio
async def test_missing_days_are_left_out_and_an_empty_window_uses_the_last_week(hass):
    c = await _zone(hass)
    kc = c.number("crop_coefficient")
    c.store.state.et0_day_history = _history([None, 4.0, None, 2.0])
    _watered_days_ago(c, 3.5)
    assert c.fao56_daily_demand_mm() == pytest.approx(4.0 * kc)  # only the day that has one
    c.store.state.et0_day_history = _history([None, None, 3.0, 5.0])
    _watered_days_ago(c, 1.5)  # window: yesterday only, which has none
    assert c.fao56_daily_demand_mm() == pytest.approx(4.0 * kc)  # the last seven days instead


@pytest.mark.asyncio
async def test_without_any_fao56_day_the_zone_uses_its_tier_target(hass):
    c = await _zone(hass)
    c.store.state.et0_day_history = []
    assert c.fao56_daily_demand_mm() is None and c.et_weekly_target_mm() is None
    assert c._routine_plan().target_weekly_mm == pytest.approx(c.tier_weekly_target_mm() * c.routine_target_scale())


@pytest.mark.asyncio
async def test_tier_and_et_curve_zones_are_not_changed(hass):
    c = await _zone(hass, model=DEMAND_MODEL_TIERS)
    c.store.state.et0_day_history = _history([6.0] * 7)
    assert c.et_weekly_target_mm() is None
    c.store.state.demand_model = DEMAND_MODEL_ET
    hargreaves = c.et_weekly_target_mm()
    assert hargreaves is None or hargreaves != pytest.approx(42.0 * c.number("crop_coefficient"))


@pytest.mark.asyncio
async def test_a_long_gap_counts_at_most_two_weeks(hass):
    c = await _zone(hass)
    c.store.state.et0_day_history = _history([3.0] * 14)
    _watered_days_ago(c, 40)
    assert c.fao56_daily_demand_mm() == pytest.approx(3.0 * c.number("crop_coefficient"))


@pytest.mark.asyncio
async def test_why_names_the_fao56_method(hass):
    c = await _zone(hass)
    c.store.state.et0_day_history = _history([5.0] * 7)
    items = {i["id"]: i["text"] for i in why.explain(c)}
    assert "FAO-56" in items["method"]


@pytest.mark.asyncio
async def test_why_says_where_each_fao56_input_came_from(hass):
    c = await _zone(hass)
    c.store.state.et0_day_history = [
        {"date": (dt_util.now().date() - timedelta(days=1)).isoformat(), "et0": 4.2,
         "sources": {"humidity": "rh_min_max", "wind": "default", "solar": "estimated"}},
    ]
    text = {i["id"]: i["text"] for i in why.explain(c)}["fao56_inputs"]
    assert "4.2" in text and "your sensor" in text and "the zone's setting" in text and "estimated" in text
    c.store.state.demand_model = DEMAND_MODEL_TIERS
    assert "fao56_inputs" not in {i["id"] for i in why.explain(c)}


@pytest.mark.asyncio
async def test_the_sensors_show_the_fao56_figures_for_comparison_on_any_zone(hass):
    from homeassistant.helpers import entity_registry as er

    c = await _zone(hass, model=DEMAND_MODEL_TIERS)
    c.store.state.et0_day_history = _history([5.0] * 7)
    c.store.state.et0_day_history[0]["sources"] = {"humidity": "weather", "wind": "default", "solar": "estimated"}
    _watered_days_ago(c, 3)
    reg = er.async_get(hass)
    ids = {e.unique_id: e.entity_id for e in reg.entities.values() if e.config_entry_id == c.entry.entry_id}
    et0 = next(v for k, v in ids.items() if k.endswith("_reference_et0_3d"))
    weekly = next(v for k, v in ids.items() if k.endswith("_routine_weekly_target"))
    from homeassistant.helpers.entity_component import async_update_entity
    await async_update_entity(hass, et0)
    await async_update_entity(hass, weekly)
    a = hass.states.get(et0).attributes
    assert a["fao56_et0_mm"] == 5.0 and a["fao56_sources"]["humidity"] == "weather" and len(a["fao56_daily_et0_mm"]) == 7
    w = hass.states.get(weekly).attributes
    assert w["source"] == "temperature_tiers"
    assert w["fao56_weekly_target_mm"] == pytest.approx(35.0 * c.number("crop_coefficient"), abs=0.01)
    assert w["tier_weekly_target_mm"] == pytest.approx(c.tier_weekly_target_mm(), abs=0.01)


@pytest.mark.asyncio
async def test_two_weeks_of_fao56_days_raise_the_switch_offer_and_the_fix_switches(hass):
    from homeassistant.helpers import issue_registry as ir

    from custom_components.zoneflow import issues, repairs

    c = await _zone(hass, model=DEMAND_MODEL_TIERS)
    issue_id = f"{c.entry.entry_id}_fao56_offer"
    registry = ir.async_get(hass)

    c.store.state.et0_day_history = _history([4.0] * 13)  # not two weeks yet
    issues.async_check(c)
    assert registry.async_get_issue(DOMAIN, issue_id) is None

    c.store.state.et0_day_history = _history([4.0] * 14)
    issues.async_check(c)
    issue = registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None and issue.is_fixable
    current, fao = c.fao56_comparison()
    assert fao == pytest.approx(28.0 * c.number("crop_coefficient") * c.routine_target_scale())
    assert issue.translation_placeholders["fao56"] and issue.translation_placeholders["current"]

    flow = await repairs.async_create_fix_flow(hass, issue_id, issue.data)
    flow.hass = hass
    form = await flow.async_step_init()
    assert form["type"] == "menu" and form["description_placeholders"]["zone"] == c.entry.title
    assert list(form["menu_options"]) == ["switch", "keep"]
    done = await flow.async_step_switch()
    assert done["type"] == "create_entry" and c.store.state.demand_model == DEMAND_MODEL_FAO56

    issues.async_check(c)  # on FAO-56 now: no offer
    assert registry.async_get_issue(DOMAIN, issue_id) is None


@pytest.mark.asyncio
async def test_opening_the_fao56_offer_changes_nothing_until_it_is_submitted(hass):
    """Through Home Assistant's own repairs flow manager: it hands the first step the issue id as
    its input, which switched the zone just by opening the offer (1.8.3)."""
    from homeassistant.setup import async_setup_component

    from custom_components.zoneflow import issues

    assert await async_setup_component(hass, "repairs", {})
    c = await _zone(hass, model=DEMAND_MODEL_TIERS)
    c.store.state.et0_day_history = _history([4.0] * 14)
    issues.async_check(c)
    manager = hass.data["repairs"]["flow_manager"]
    form = await manager.async_init(DOMAIN, data={"issue_id": f"{c.entry.entry_id}_fao56_offer"})
    assert form["type"] == "menu"
    assert c.store.state.demand_model == DEMAND_MODEL_TIERS
    done = await manager.async_configure(form["flow_id"], {"next_step_id": "switch"})
    assert done["type"] == "create_entry" and c.store.state.demand_model == DEMAND_MODEL_FAO56


@pytest.mark.asyncio
async def test_keeping_the_current_model_closes_the_offer_for_good(hass):
    from homeassistant.helpers import issue_registry as ir
    from homeassistant.setup import async_setup_component

    from custom_components.zoneflow import issues

    assert await async_setup_component(hass, "repairs", {})
    c = await _zone(hass, model=DEMAND_MODEL_TIERS)
    c.store.state.et0_day_history = _history([4.0] * 14)
    issues.async_check(c)
    issue_id = f"{c.entry.entry_id}_fao56_offer"
    manager = hass.data["repairs"]["flow_manager"]
    menu = await manager.async_init(DOMAIN, data={"issue_id": issue_id})
    done = await manager.async_configure(menu["flow_id"], {"next_step_id": "keep"})
    await hass.async_block_till_done()
    assert done["type"] == "create_entry" and c.store.state.demand_model == DEMAND_MODEL_TIERS
    issues.async_check(c)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    assert c.store.state.fao56_offer_declined is True
    assert await hass.config_entries.async_reload(c.entry.entry_id)  # the answer is saved with the zone
    await hass.async_block_till_done()
    assert hass.data[DOMAIN][c.entry.entry_id].store.state.fao56_offer_declined is True


@pytest.mark.asyncio
async def test_a_new_zone_starts_on_fao56_and_a_saved_zone_keeps_its_model(hass, hass_storage, tmp_path):
    from dataclasses import asdict

    from custom_components.zoneflow.const import STORAGE_VERSION
    from custom_components.zoneflow.state_store import IrrigationState

    await _seed_source_entities(hass)
    new = make_entry(hass, csv_path=str(tmp_path / "new.csv"))
    assert await hass.config_entries.async_setup(new.entry_id)
    await hass.async_block_till_done()
    assert hass.data[DOMAIN][new.entry_id].demand_model == DEMAND_MODEL_FAO56

    saved = make_entry(hass, csv_path=str(tmp_path / "saved.csv"))
    old = {k: v for k, v in asdict(IrrigationState()).items() if k != "demand_model"}  # saved before the model was stored
    hass_storage[f"{DOMAIN}_{saved.entry_id}"] = {"version": STORAGE_VERSION, "key": f"{DOMAIN}_{saved.entry_id}", "data": old}
    assert await hass.config_entries.async_setup(saved.entry_id)
    await hass.async_block_till_done()
    assert hass.data[DOMAIN][saved.entry_id].demand_model == DEMAND_MODEL_TIERS
