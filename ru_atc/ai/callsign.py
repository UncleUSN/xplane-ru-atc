"""Позывной AI-борта так, как он звучит в русском эфире.

В плане и протоколе борт записан кодом ИКАО: ``AFL1234``, ``SBI25``, ``PBD6105``.
В эфире это «Аэрофлот 1234», «Сибирь 25», «Победа 6105». Таблица компаний —
та же, что у разбора речи пилота. Регистрация ``RA-73123`` остаётся «RA 73123».
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, Optional

from ..phraseology.callsign import DEFAULT_AIRLINES, airline_table, extract_callsign
from ..phraseology.numbers import digits_to_words
from ..phraseology.parser import normalize

_ICAO_FLIGHT = re.compile(r"^([A-Z]{3})(\d{1,4})$")
_REG = re.compile(r"^(?:RA|РА)[-\s]?(\d{4,5})$", re.IGNORECASE)
_SPOKEN_REG = re.compile(r"^(?:RA|ра)\s+(\d{4,5})$", re.IGNORECASE)


@dataclass(frozen=True)
class SpokenCallsign:
    """Позывной для экрана и для синтеза."""

    spoken: str
    number: str
    kind: str  # airline | registration | raw
    icao: str = ""

    @property
    def label(self) -> str:
        return f"{self.spoken} {self.number}".strip()

    @property
    def speech(self) -> str:
        num = self.number
        spoken_num = digits_to_words(num) if num.isdigit() else num
        return f"{self.spoken} {spoken_num}".strip()


def _flight_number(raw: str) -> str:
    digits = "".join(ch for ch in str(raw) if ch.isdigit())
    return digits.lstrip("0") or ("0" if digits else "")


def spoken_callsign(
    raw: str,
    airline: Optional[str] = None,
    airlines: Optional[Dict[str, str]] = None,
) -> SpokenCallsign:
    """Собрать русский позывной из кода борта, кода компании или уже сказанной формы.

    ``AFL1234`` и пара ``airline=AFL`` дают «Аэрофлот 1234». Если компания
    неизвестна, в эфир уходит исходный код и номер, без выдуманного имени.
    """
    table = airline_table(airlines)
    text = " ".join(str(raw or "").split())
    code = str(airline or "").strip().upper()

    if not text and code:
        name = table.get(code, code)
        return SpokenCallsign(name, "", "airline" if code in table else "raw", code)

    compact = text.replace(" ", "").replace("-", "").upper()
    reg = _REG.fullmatch(text.replace(" ", "")) or _REG.fullmatch(compact)
    if reg:
        return SpokenCallsign("RA", reg.group(1), "registration")

    heard = extract_callsign(normalize(text), airlines)
    if heard:
        return SpokenCallsign(heard.spoken, heard.number, heard.kind, heard.icao)

    spoken_reg = _SPOKEN_REG.fullmatch(text)
    if spoken_reg:
        return SpokenCallsign("RA", spoken_reg.group(1), "registration")

    flight = _ICAO_FLIGHT.fullmatch(compact)
    prefix = ""
    number = ""
    if flight:
        prefix, number = flight.group(1), _flight_number(flight.group(2))
    elif code and compact.isdigit():
        prefix, number = code, _flight_number(compact)
    elif code and compact.startswith(code) and compact[len(code):].isdigit():
        prefix, number = code, _flight_number(compact[len(code):])
    elif compact.isdigit():
        prefix, number = code, _flight_number(compact)

    if prefix:
        if prefix in table:
            return SpokenCallsign(table[prefix], number, "airline", prefix)
        if prefix in DEFAULT_AIRLINES:
            return SpokenCallsign(DEFAULT_AIRLINES[prefix], number, "airline", prefix)
        return SpokenCallsign(prefix, number, "raw", prefix)

    if code and code in table:
        tail = _flight_number(text) if any(ch.isdigit() for ch in text) else ""
        return SpokenCallsign(table[code], tail, "airline", code)

    return SpokenCallsign(text, "", "raw")
