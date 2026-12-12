"""Upgrading from 1.8.4 to 1.8.5. The 1.8.4 file has no `fao56_offer_declined`: the zone loads not
declined, keeps its water demand model and is still offered FAO-56."""
import pytest

from custom_components.zoneflow.const import DEMAND_MODEL_TIERS

from .test_upgrade_from_1_8_2 import _boot


@pytest.mark.asyncio
async def test_a_1_8_4_file_loads_with_the_offer_not_declined(hass, fake_valve_services, hass_storage, tmp_path):
    zone = await _boot(hass, hass_storage, tmp_path, drop=("fao56_offer_declined",), demand_model=DEMAND_MODEL_TIERS)
    assert zone.store.state.fao56_offer_declined is False
    assert zone.demand_model == DEMAND_MODEL_TIERS
