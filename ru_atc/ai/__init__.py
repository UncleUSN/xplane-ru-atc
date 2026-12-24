"""Русская фразеология AI-пилотов: позывной, запросы и повтор указаний."""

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
    "AtcInstruction",
    "GroundAtc",
    "GroundFlight",
    "SpokenCallsign",
    "TowerAtc",
    "TowerFlight",
    "enqueue_ai_phrase",
    "instruction_keys",
    "spoken_callsign",
]
