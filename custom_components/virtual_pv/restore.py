"""Last recorded state of a counter, for a start after Home Assistant was not shut down properly.

HA saves its restore data every 15 min and on a clean stop. After a crash, a
power cut or a killed container it is up to 15 min old, and a counter restored
from it alone would go backwards. The recorder writes every few seconds, so its
last state is at most seconds behind.
"""

from __future__ import annotations

import logging

from sqlalchemy.exc import SQLAlchemyError

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.history import get_last_state_changes
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers.entity import Entity
from homeassistant.util.unit_conversion import EnergyConverter

_LOGGER = logging.getLogger(__name__)

# The newest rows can be "unavailable" (written while HA starts).
STATES_READ = 10


def _is_number(state: State) -> bool:
    try:
        float(state.state)
    except ValueError:
        return False
    return True


def is_foreign(entity: Entity, stored: State) -> bool:
    """True if the state is older than the entity: left by a deleted one with the same entity id."""
    return entity.registry_entry is not None and stored.last_updated < entity.registry_entry.created_at


async def async_newer_recorded_state(hass: HomeAssistant, stored: State, unit: str) -> tuple[float, State] | None:
    """The entity's last recorded value (in the given unit) and state if newer than the stored one, else None."""
    if "recorder" not in hass.config.components:
        return None
    entity_id = stored.entity_id
    try:
        states = await get_instance(hass).async_add_executor_job(
            get_last_state_changes, hass, STATES_READ, entity_id
        )
    except SQLAlchemyError as err:
        _LOGGER.warning("Could not read the last recorded state of %s: %s", entity_id, err)
        return None
    numeric = [s for s in states.get(entity_id, []) if _is_number(s)]
    if not numeric:
        return None
    last = max(numeric, key=lambda s: s.last_updated)
    # by time, not by value: after a counter reset the newer value is the smaller one
    shown_unit = last.attributes.get("unit_of_measurement")  # the user can choose another one
    if last.last_updated <= stored.last_updated or shown_unit not in EnergyConverter.VALID_UNITS:
        return None
    _LOGGER.debug("%s: restored from the recorder (%s, saved value %s)", entity_id, last.state, stored.state)
    return EnergyConverter.convert(float(last.state), shown_unit, unit), last
