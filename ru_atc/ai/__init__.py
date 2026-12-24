"""Русская фразеология AI-пилотов: позывной, запросы и повтор указаний."""

from .approach import ApproachAtc, ApproachFlight, fl_to_ft, plan_fixes, units_from_airport
from .callsign import SpokenCallsign, spoken_callsign
from .ground import GroundAtc, GroundFlight
from .sequence import (
    PLAYER_IDENT,
    RunwaySequencer,
    SequenceAircraft,
    SequenceSlot,
    exit_taxiway,
    strips_from_apt,
)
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
    "PLAYER_IDENT",
    "RunwaySequencer",
    "SequenceAircraft",
    "SequenceSlot",
    "SpokenCallsign",
    "TowerAtc",
    "TowerFlight",
    "exit_taxiway",
    "strips_from_apt",
    "enqueue_ai_phrase",
    "fl_to_ft",
    "instruction_keys",
    "plan_fixes",
    "spoken_callsign",
    "units_from_airport",
]
