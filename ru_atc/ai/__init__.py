"""Русская фразеология AI-пилотов: позывной, запросы и повтор указаний."""

from .approach import ApproachAtc, ApproachFlight, fl_to_ft, plan_fixes, units_from_airport
from .callsign import SpokenCallsign, spoken_callsign
from .ground import GroundAtc, GroundFlight
from .tower import TowerAtc, TowerFlight
from .phraseology import (
    REQUEST_KINDS,
    READBACK_KINDS,
    AiPhrase,
    AiPilotRadio,
    AtcInstruction,
    enqueue_ai_phrase,
    instruction_keys,
)

__all__ = [
    "REQUEST_KINDS",
    "READBACK_KINDS",
    "AiPhrase",
    "AiPilotRadio",
    "ApproachAtc",
    "ApproachFlight",
    "AtcInstruction",
    "GroundAtc",
    "GroundFlight",
    "SpokenCallsign",
    "TowerAtc",
    "TowerFlight",
    "enqueue_ai_phrase",
    "fl_to_ft",
    "instruction_keys",
    "plan_fixes",
    "spoken_callsign",
    "units_from_airport",
]
