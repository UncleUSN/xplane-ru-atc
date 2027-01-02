"""Запросы и readback AI-пилота на русской фразеологии.

Числа, частоты, курсы, высоты, эшелоны, ВПП и ответчик идут через
``phraseology.numbers`` и тот же ``Renderer``, что у диспетчера.
Рулёжка звучит фонетическим алфавитом, как в маршруте руления:
«по Альфа, Браво». Повтор указания содержит все ключевые элементы:
полосу, маршрут, высоту, курс, частоту, давление, код.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from ..phraseology.names import PHONETIC, approach_type, translit
from ..phraseology.numbers import int_to_words
from ..phraseology.render import Renderer
from ..radio_bus import ROLE_AI, RadioBus, RadioTransmission
from .callsign import SpokenCallsign, spoken_callsign

REQUEST_KINDS: Tuple[str, ...] = (
    "startup",
    "pushback",
    "push_start",
    "taxi",
    "ready_preliminary",
    "ready_executive",
    "check_in_ground",
    "check_in_tower",
    "check_in_radar",
    "check_in_approach",
    "runway_vacated",
    "go_around",
    "request_landing",
)

READBACK_KINDS: Tuple[str, ...] = (
    "startup",
    "pushback",
    "push_start",
    "taxi",
    "hold_short",
    "cross_runway",
    "give_way",
    "pass_traffic",
    "continue_taxi",
    "lineup",
    "takeoff",
    "landing",
    "go_around",
    "continue_approach",
    "vacate",
    "climb",
    "descend",
    "heading",
    "speed",
    "hold",
    "direct",
    "approach",
    "contact",
    "qnh",
    "qfe",
    "squawk",
)

_TAXI_NAME = re.compile(r"^([A-Za-z]+)(\d+)?$")
_KIND_ALIASES = {
    "request_startup": "startup",
    "request_pushback": "pushback",
    "request_push_start": "push_start",
    "request_taxi": "taxi",
    "ready_departure": "ready_executive",
    "request_lineup": "ready_preliminary",
    "runway_vacated": "runway_vacated",
    "going_around": "go_around",
    "ready_landing": "request_landing",
    "request_landing": "request_landing",
    "continue": "continue_approach",
    "continue_approach": "continue_approach",
    "vacate": "vacate",
    "vacate_runway": "vacate",
    "exit_runway": "vacate",
    "holdshort": "hold_short",
    "hold-short": "hold_short",
    "cross": "cross_runway",
    "crossing": "cross_runway",
    "giveway": "give_way",
    "continue_taxi": "continue_taxi",
    "continue_taxiing": "continue_taxi",
    "frequency": "contact",
    "handoff": "contact",
    "flight_level": "climb",
}


def _norm_kind(kind: str) -> str:
    key = str(kind or "").strip().lower().replace(" ", "_")
    return _KIND_ALIASES.get(key, key)


def taxiway_words(name: str) -> Tuple[str, str]:
    """'A' → ('Альфа', 'альфа'); 'M4' → ('Майк 4', 'майк четыре')."""
    text = str(name or "").strip()
    match = _TAXI_NAME.match(text)
    if not match:
        return text, text
    letters, number = match.group(1), match.group(2)
    disp: List[str] = []
    speech: List[str] = []
    for ch in letters.upper():
        word = PHONETIC.get(ch)
        if word is None:
            return text, text
        disp.append(word[:1].upper() + word[1:])
        speech.append(word)
    shown = " ".join(disp)
    spoken = " ".join(speech)
    if number is not None:
        shown = f"{shown} {int(number)}"
        spoken = f"{spoken} {int_to_words(int(number))}"
    return shown, spoken


def _knots_word(n: int) -> str:
    n100, n10 = n % 100, n % 10
    if 10 <= n100 < 20 or n10 == 0 or n10 >= 5:
        return "узлов"
    if n10 == 1:
        return "узел"
    return "узла"


def _mm_word(n: int) -> str:
    n100, n10 = n % 100, n % 10
    if 10 <= n100 < 20 or n10 == 0 or n10 >= 5:
        return "миллиметров"
    if n10 == 1:
        return "миллиметр"
    return "миллиметра"


def _fix_display(name: str) -> str:
    return str(name or "").strip().upper()


def _fix_speech(name: str) -> str:
    raw = str(name or "").strip()
    if not raw:
        return ""
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9]*", raw):
        return translit(raw)
    return raw


def _clean_runway(rwy: str) -> str:
    return str(rwy or "").strip().upper().replace(" ", "")


@dataclass
class AtcInstruction:
    """Указание диспетчера, которое AI повторяет целиком.

    ``kind`` задаёт тип. Остальные поля — ключевые элементы: если они
    заполнены, readback их называет, даже когда тип соседний
    (руление вместе с hold short, набор вместе с курсом).
    """

    kind: str
    runway: str = ""
    taxiways: Tuple[str, ...] = ()
    hold_short_runway: str = ""
    give_way_to: str = ""
    altitude_ft: Optional[int] = None
    level: Optional[int] = None
    heading: Optional[int] = None
    speed_kt: Optional[int] = None
    hold_fix: str = ""
    direct_fix: str = ""
    approach: str = ""
    station: str = ""
    freq: Optional[float] = None
    qnh: Optional[int] = None
    qfe: Optional[int] = None
    qfe_mmhg: bool = True
    squawk: str = ""
    dest: str = ""
    stand: str = ""
    wind: str = ""

    def __post_init__(self) -> None:
        self.kind = _norm_kind(self.kind)
        self.runway = _clean_runway(self.runway)
        self.hold_short_runway = _clean_runway(self.hold_short_runway)
        self.taxiways = tuple(str(x).strip() for x in self.taxiways if str(x).strip())
        self.give_way_to = " ".join(str(self.give_way_to or "").split())
        self.hold_fix = str(self.hold_fix or "").strip()
        self.direct_fix = str(self.direct_fix or "").strip()
        self.approach = str(self.approach or "").strip()
        self.station = " ".join(str(self.station or "").split())
        self.squawk = "".join(ch for ch in str(self.squawk or "") if ch.isdigit())
        self.dest = str(self.dest or "").strip().lower()
        self.stand = str(self.stand or "").strip()
        self.wind = str(self.wind or "").strip()
        if self.altitude_ft is not None:
            self.altitude_ft = int(self.altitude_ft)
        if self.level is not None:
            self.level = int(self.level)
        if self.heading is not None:
            # В эфире север — курс 360, не 000: 0 и 360 остаются 360.
            wrapped = int(self.heading) % 360
            self.heading = 360 if wrapped == 0 else wrapped
        if self.speed_kt is not None:
            self.speed_kt = int(self.speed_kt)
        if self.freq is not None:
            self.freq = float(self.freq)
        if self.qnh is not None:
            self.qnh = int(self.qnh)
        if self.qfe is not None:
            self.qfe = int(self.qfe)


@dataclass(frozen=True)
class AiPhrase:
    """Готовая реплика AI: экран, синтез и позывной."""

    display: str
    speech: str
    callsign: str
    kind: str
    role: str = "request"
    keys: Tuple[str, ...] = field(default_factory=tuple)

    def contains_keys(self, keys: Iterable[str]) -> bool:
        text = self.display.lower().replace("ё", "е")
        return all(str(key).lower().replace("ё", "е") in text for key in keys)


def instruction_keys(ins: AtcInstruction) -> Tuple[str, ...]:
    """Фрагменты экрана, которые обязан содержать readback этого указания."""
    keys: List[str] = []
    kind = ins.kind
    if kind in ("startup", "push_start"):
        keys.append("запуск")
    if kind in ("pushback", "push_start"):
        keys.append("буксировк")
    if kind == "taxi":
        keys.append("рул")
        if ins.dest == "stand":
            keys.append("стоянк")
        else:
            keys.append("предварительн")
    if kind == "hold_short" or ins.hold_short_runway:
        keys.append("впп")
        keys.append("ожида")
    if kind == "cross_runway":
        keys.extend(("пересека", "впп"))
    if kind == "give_way" or (ins.give_way_to and kind != "pass_traffic"):
        keys.append("уступа")
        if ins.give_way_to:
            other = spoken_callsign(ins.give_way_to)
            keys.append(other.spoken.lower() if other.spoken else ins.give_way_to.lower())
            if other.number:
                keys.append(other.number)
    if kind == "pass_traffic":
        keys.append("ожида")
        keys.append("пропуск")
        if ins.give_way_to:
            other = spoken_callsign(ins.give_way_to)
            keys.append(other.spoken.lower() if other.spoken else ins.give_way_to.lower())
            if other.number:
                keys.append(other.number)
    if kind == "lineup":
        keys.extend(("исполнительн", "впп"))
    if kind == "takeoff":
        keys.extend(("впп", "взлет"))
    if kind == "landing":
        keys.extend(("впп", "посадк"))
    if kind == "go_around":
        keys.append("второй круг")
    if kind == "continue_approach":
        keys.append("продолжа")
    if kind == "continue_taxi":
        keys.append("продолжа")
        keys.append("рулен")
    if kind == "vacate":
        keys.append("освобожда")
    if kind == "climb":
        keys.append("набира")
    if kind == "descend":
        keys.append("снижа")
    if ins.runway:
        keys.append("впп")
        keys.append(ins.runway[:2].lstrip("0") or ins.runway[:2])
    if ins.hold_short_runway:
        keys.append(ins.hold_short_runway[:2].lstrip("0") or ins.hold_short_runway[:2])
    for twy in ins.taxiways:
        shown, _speech = taxiway_words(twy)
        keys.append(shown.split()[0].lower())
    if ins.level is not None:
        keys.extend(("эшелон", str(ins.level)))
    if ins.altitude_ft is not None:
        keys.append(str(ins.altitude_ft))
    if ins.heading is not None or kind == "heading":
        keys.append("курс")
        if ins.heading is not None:
            keys.append(f"{ins.heading:03d}" if ins.heading >= 100 else str(ins.heading))
    if ins.speed_kt is not None or kind == "speed":
        keys.append("скорост")
        if ins.speed_kt is not None:
            keys.append(str(ins.speed_kt))
    if kind == "hold" or ins.hold_fix:
        keys.append("ожида")
        if ins.hold_fix:
            keys.append(_fix_display(ins.hold_fix).lower())
    if kind == "direct" or ins.direct_fix:
        keys.append("прямо")
        if ins.direct_fix:
            keys.append(_fix_display(ins.direct_fix).lower())
    if kind == "approach" or ins.approach:
        keys.append("заход")
        app = approach_type(ins.approach) or ins.approach
        if app:
            keys.append(app.lower())
    if kind == "contact" or ins.freq is not None:
        if ins.station:
            keys.append(ins.station.lower())
        if ins.freq is not None:
            shown = f"{ins.freq:.3f}".rstrip("0").rstrip(".")
            if shown.endswith("."):
                shown += "0"
            keys.append(shown if "." in shown else shown)
            # частота на экране без хвостовых нулей, как freq_display
            from ..phraseology.numbers import freq_display
            keys.append(freq_display(ins.freq))
    if ins.qnh is not None or kind == "qnh":
        keys.append("qnh")
        if ins.qnh is not None:
            keys.append(str(ins.qnh))
    if ins.qfe is not None or kind == "qfe":
        keys.append("qfe")
        if ins.qfe is not None:
            keys.append(str(ins.qfe))
    if ins.squawk or kind == "squawk":
        keys.append("ответчик")
        if ins.squawk:
            keys.append(ins.squawk)
    if ins.stand and ins.dest == "stand":
        keys.append(ins.stand)
    # уникальные, порядок сохраняем
    seen = set()
    out: List[str] = []
    for key in keys:
        token = str(key).strip()
        if not token:
            continue
        low = token.lower()
        if low in seen:
            continue
        seen.add(low)
        out.append(token)
    return tuple(out)


class AiPilotRadio:
    """Сборщик фраз одного AI-борта."""

    def __init__(
        self,
        callsign: str,
        *,
        airline: Optional[str] = None,
        airlines: Optional[Dict[str, str]] = None,
        levels_digit_by_digit: bool = False,
    ) -> None:
        self.identity: SpokenCallsign = spoken_callsign(callsign, airline, airlines)
        self.renderer = Renderer(
            self.identity.spoken, self.identity.number, levels_digit_by_digit,
        )
        self.freq: Optional[float] = None

    @property
    def callsign(self) -> str:
        return self.identity.label

    def tune(self, freq: float) -> float:
        """Переключить рабочую частоту борта. Следующая передача идёт уже на ней."""
        self.freq = float(freq)
        return self.freq

    def request(self, kind: str, **kwargs) -> AiPhrase:
        key = _norm_kind(kind)
        builders = {
            "startup": self.request_startup,
            "pushback": self.request_pushback,
            "push_start": self.request_push_start,
            "taxi": self.request_taxi,
            "ready_preliminary": self.ready_preliminary,
            "ready_executive": self.ready_executive,
            "check_in_ground": self.check_in_ground,
            "check_in_tower": self.check_in_tower,
            "check_in_radar": self.check_in_radar,
            "check_in_approach": self.check_in_approach,
            "runway_vacated": self.report_runway_vacated,
            "go_around": self.report_go_around,
            "request_landing": self.request_landing,
        }
        if key not in builders:
            raise ValueError(f"неизвестный запрос AI: {kind}")
        return builders[key](**kwargs)

    def request_startup(self, station: str = "", stand: str = "") -> AiPhrase:
        return self._request("startup", station, self._with_stand("разрешите запуск", stand))

    def request_pushback(self, station: str = "", stand: str = "") -> AiPhrase:
        return self._request("pushback", station, self._with_stand("разрешите буксировку", stand))

    def request_push_start(self, station: str = "", stand: str = "") -> AiPhrase:
        return self._request(
            "push_start", station, self._with_stand("разрешите буксировку и запуск", stand),
        )

    def request_taxi(self, station: str = "", runway: str = "") -> AiPhrase:
        body = "разрешите руление"
        if runway:
            body += f", ВПП {{rwy:{_clean_runway(runway)}}}"
        return self._request("taxi", station, body)

    def ready_preliminary(self, station: str = "", runway: str = "") -> AiPhrase:
        body = "на предварительном, разрешите исполнительный"
        if runway:
            body += f", ВПП {{rwy:{_clean_runway(runway)}}}"
        return self._request("ready_preliminary", station, body)

    def ready_executive(self, station: str = "", runway: str = "") -> AiPhrase:
        body = "на исполнительном, к взлёту готов"
        if runway:
            body += f", ВПП {{rwy:{_clean_runway(runway)}}}"
        return self._request("ready_executive", station, body)

    def check_in_ground(self, station: str = "", stand: str = "", greet: str = "здравствуйте") -> AiPhrase:
        parts = [greet] if greet else []
        if stand:
            parts.append(self._stand_clause(stand))
        parts.append("на связи")
        return self._request("check_in_ground", station, ", ".join(p for p in parts if p))

    def check_in_tower(
        self,
        station: str = "",
        runway: str = "",
        *,
        arrival: bool = False,
        greet: str = "здравствуйте",
    ) -> AiPhrase:
        parts = [greet] if greet else []
        if arrival:
            parts.append("на посадочном")
        else:
            parts.append("на предварительном")
        if runway:
            parts.append(f"ВПП {{rwy:{_clean_runway(runway)}}}")
        return self._request("check_in_tower", station, ", ".join(p for p in parts if p))

    def check_in_radar(
        self,
        station: str = "",
        *,
        altitude_ft: Optional[int] = None,
        level: Optional[int] = None,
        climbing_to_ft: Optional[int] = None,
        climbing_to_fl: Optional[int] = None,
        greet: str = "добрый день",
    ) -> AiPhrase:
        parts = [greet] if greet else []
        parts.append("в наборе")
        # «прохожу» отделяет текущую высоту от заданной: иначе «в наборе, 2000 футов»
        # разбирается как цель набора.
        parts.extend(self._level_bits(
            altitude_ft, level, climbing_to_ft, climbing_to_fl, climb=True, passing=True,
        ))
        return self._request("check_in_radar", station, ", ".join(p for p in parts if p))

    def check_in_approach(
        self,
        station: str = "",
        *,
        altitude_ft: Optional[int] = None,
        level: Optional[int] = None,
        descending_to_ft: Optional[int] = None,
        descending_to_fl: Optional[int] = None,
        greet: str = "добрый день",
    ) -> AiPhrase:
        parts = [greet] if greet else []
        bits = self._level_bits(
            altitude_ft, level, descending_to_ft, descending_to_fl, climb=False,
        )
        if bits:
            parts.extend(bits)
        else:
            parts.append("на связи")
        return self._request("check_in_approach", station, ", ".join(p for p in parts if p))

    def request_landing(self, station: str = "", runway: str = "") -> AiPhrase:
        body = "к посадке готов"
        if runway:
            body += f", ВПП {{rwy:{_clean_runway(runway)}}}"
        return self._request("request_landing", station, body)

    def report_runway_vacated(self, station: str = "", runway: str = "") -> AiPhrase:
        body = "полосу освободил"
        if runway:
            body = f"ВПП {{rwy:{_clean_runway(runway)}}} освободил"
        if station:
            return self._request("runway_vacated", station, body)
        return self._phrase("runway_vacated", f"{body}, {{cs}}", role="report")

    def report_go_around(self, station: str = "") -> AiPhrase:
        if station:
            return self._request("go_around", station, "ухожу на второй круг")
        return self._phrase("go_around", "ухожу на второй круг, {cs}", role="report")

    def readback(self, instruction: AtcInstruction | str, **kwargs) -> AiPhrase:
        if isinstance(instruction, str):
            instruction = AtcInstruction(kind=instruction, **kwargs)
        elif kwargs:
            raise TypeError("именованные поля указания передают вместе со строкой kind")
        ins = instruction
        if ins.kind not in READBACK_KINDS:
            raise ValueError(f"неизвестный тип указания: {ins.kind}")
        display_parts, speech_parts = self._readback_parts(ins)
        display_parts.append("{cs}")
        speech_parts.append("{cs}")
        disp, speech = self._render_pair(", ".join(display_parts), ", ".join(speech_parts))
        keys = instruction_keys(ins) + (self.callsign,)
        return AiPhrase(disp, speech, self.callsign, ins.kind, role="readback", keys=keys)

    def _readback_parts(self, ins: AtcInstruction) -> Tuple[List[str], List[str]]:
        d: List[str] = []
        s: List[str] = []
        kind = ins.kind

        if kind == "push_start":
            d.append("буксировку и запуск разрешили")
            s.append("буксировку и запуск разрешили")
        elif kind == "pushback":
            d.append("буксировку разрешили")
            s.append("буксировку разрешили")
        elif kind == "startup":
            d.append("запуск разрешили")
            s.append("запуск разрешили")
        elif kind == "taxi":
            self._taxi_clause(ins, d, s)
        elif kind == "hold_short":
            rwy = ins.hold_short_runway or ins.runway
            d.append(f"ожидаю перед ВПП {{rwy:{rwy}}}" if rwy else "ожидаю перед ВПП")
            s.append(d[-1])
        elif kind == "cross_runway":
            rwy = ins.runway
            d.append(f"пересекаю ВПП {{rwy:{rwy}}}" if rwy else "пересекаю ВПП")
            s.append(d[-1])
        elif kind == "give_way":
            other_d, other_s = self._other_forms(ins.give_way_to)
            d.append(f"уступаю борту {other_d}" if other_d else "уступаю")
            s.append(f"уступаю борту {other_s}" if other_s else "уступаю")
        elif kind == "pass_traffic":
            other_d, other_s = self._other_forms(ins.give_way_to)
            d.append(f"ожидаю, пропускаю {other_d}" if other_d else "ожидаю")
            s.append(f"ожидаю, пропускаю {other_s}" if other_s else "ожидаю")
        elif kind == "continue_taxi":
            d.append("продолжаю руление")
            s.append("продолжаю руление")
        elif kind == "lineup":
            rwy = ins.runway
            d.append(
                f"занимаю исполнительный старт ВПП {{rwy:{rwy}}}" if rwy
                else "занимаю исполнительный старт"
            )
            s.append(d[-1])
        elif kind == "takeoff":
            if ins.runway:
                d.append(f"ВПП {{rwy:{ins.runway}}}")
                s.append(d[-1])
            d.append("взлетаю")
            s.append("взлетаю")
        elif kind == "landing":
            if ins.runway:
                d.append(f"ВПП {{rwy:{ins.runway}}}")
                s.append(d[-1])
            d.append("посадку разрешили")
            s.append("посадку разрешили")
        elif kind == "go_around":
            d.append("ухожу на второй круг")
            s.append("ухожу на второй круг")
        elif kind == "continue_approach":
            if ins.runway:
                d.append(f"продолжаю заход, ВПП {{rwy:{ins.runway}}}")
            else:
                d.append("продолжаю заход")
            s.append(d[-1])
        elif kind == "vacate":
            if ins.runway:
                d.append(f"ВПП {{rwy:{ins.runway}}}")
                s.append(d[-1])
            if ins.taxiways:
                shown, spoken = self._taxiways_clause(ins.taxiways)
                d.append(f"освобождаю {shown}")
                s.append(f"освобождаю {spoken}")
            else:
                d.append("освобождаю ВПП")
                s.append("освобождаю ВПП")
        elif kind == "climb":
            self._vertical_clause(ins, d, s, climb=True)
        elif kind == "descend":
            self._vertical_clause(ins, d, s, climb=False)
        elif kind == "heading":
            if ins.heading is None:
                d.append("курс заданный")
                s.append("курс заданный")
            else:
                d.append(f"курс {{hdg:{ins.heading}}}")
                s.append(d[-1])
        elif kind == "speed":
            if ins.speed_kt is None:
                d.append("скорость заданная")
                s.append("скорость заданная")
            else:
                d.append(f"скорость {ins.speed_kt} {_knots_word(ins.speed_kt)}")
                s.append(f"скорость {{num:{ins.speed_kt}}} {_knots_word(ins.speed_kt)}")
        elif kind == "hold":
            if ins.hold_fix:
                d.append(f"ожидаю {_fix_display(ins.hold_fix)}")
                s.append(f"ожидаю {_fix_speech(ins.hold_fix)}")
            else:
                d.append("ожидаю")
                s.append("ожидаю")
        elif kind == "direct":
            fix = ins.direct_fix or ins.hold_fix
            if fix:
                d.append(f"прямо на {_fix_display(fix)}")
                s.append(f"прямо на {_fix_speech(fix)}")
            else:
                d.append("прямо на точку")
                s.append("прямо на точку")
        elif kind == "approach":
            app = approach_type(ins.approach) or ins.approach or "по схеме"
            bit = f"заход {app}"
            if ins.runway:
                bit += f" ВПП {{rwy:{ins.runway}}}"
            bit += " разрешили"
            d.append(bit)
            s.append(bit)
        elif kind == "contact":
            self._contact_clause(ins, d, s)
        elif kind == "qnh":
            pass
        elif kind == "qfe":
            pass
        elif kind == "squawk":
            pass

        # Соседние элементы того же указания — всегда в повторе.
        if kind not in ("taxi", "vacate") and ins.taxiways:
            shown, spoken = self._taxiways_clause(ins.taxiways)
            d.append(shown)
            s.append(spoken)
        if kind != "hold_short" and ins.hold_short_runway:
            d.append(f"перед ВПП {{rwy:{ins.hold_short_runway}}} ожидаю")
            s.append(d[-1])
        if kind not in ("give_way", "pass_traffic") and ins.give_way_to:
            other_d, other_s = self._other_forms(ins.give_way_to)
            d.append(f"уступаю борту {other_d}")
            s.append(f"уступаю борту {other_s}")
        if kind not in ("climb", "descend"):
            if ins.level is not None:
                d.append(f"{{fl:{ins.level}}}")
                s.append(d[-1])
            elif ins.altitude_ft is not None:
                d.append(f"{{alt:{ins.altitude_ft}}}")
                s.append(d[-1])
        if kind != "heading" and ins.heading is not None:
            d.append(f"курс {{hdg:{ins.heading}}}")
            s.append(d[-1])
        if kind != "speed" and ins.speed_kt is not None:
            d.append(f"скорость {ins.speed_kt} {_knots_word(ins.speed_kt)}")
            s.append(f"скорость {{num:{ins.speed_kt}}} {_knots_word(ins.speed_kt)}")
        if kind != "hold" and ins.hold_fix:
            d.append(f"ожидаю {_fix_display(ins.hold_fix)}")
            s.append(f"ожидаю {_fix_speech(ins.hold_fix)}")
        if kind != "direct" and ins.direct_fix:
            d.append(f"прямо на {_fix_display(ins.direct_fix)}")
            s.append(f"прямо на {_fix_speech(ins.direct_fix)}")
        if kind != "approach" and ins.approach:
            app = approach_type(ins.approach) or ins.approach
            bit = f"заход {app}"
            if ins.runway and kind not in ("takeoff", "landing", "lineup", "taxi"):
                bit += f" ВПП {{rwy:{ins.runway}}}"
            d.append(bit)
            s.append(bit)
        if kind != "contact" and (ins.station or ins.freq is not None):
            self._contact_clause(ins, d, s)
        if ins.qnh is not None:
            d.append(f"{{qnh:{ins.qnh}}}")
            s.append(d[-1])
        if ins.qfe is not None:
            d.append(f"QFE {ins.qfe}")
            unit = f" {_mm_word(ins.qfe)}" if ins.qfe_mmhg else ""
            s.append(f"кью эф и {int_to_words(ins.qfe)}{unit}")
        if ins.squawk:
            d.append(f"ответчик {{sq:{ins.squawk}}}")
            s.append(d[-1])
        if kind in ("qnh", "qfe", "squawk") and not d:
            # тип без значения — всё равно назвать сам элемент
            if kind == "qnh":
                d.append("QNH")
                s.append("кью эн эйч")
            elif kind == "qfe":
                d.append("QFE")
                s.append("кью эф и")
            else:
                d.append("ответчик")
                s.append("ответчик")
        return d, s

    def _taxi_clause(self, ins: AtcInstruction, d: List[str], s: List[str]) -> None:
        if ins.dest == "stand":
            if ins.stand:
                spoken = int_to_words(int(ins.stand)) if ins.stand.isdigit() else ins.stand
                d.append(f"рулю на стоянку {ins.stand}")
                s.append(f"рулю на стоянку {spoken}")
            else:
                d.append("рулю на стоянку")
                s.append("рулю на стоянку")
        else:
            if ins.runway:
                d.append(f"рулю к предварительному старту ВПП {{rwy:{ins.runway}}}")
            else:
                d.append("рулю к предварительному старту")
            s.append(d[-1])
        if ins.taxiways:
            shown, spoken = self._taxiways_clause(ins.taxiways)
            d.append(shown)
            s.append(spoken)

    def _vertical_clause(self, ins: AtcInstruction, d: List[str], s: List[str], *, climb: bool) -> None:
        if ins.level is not None:
            tag = "fl" if climb else "fla"
            d.append(f"набираю {{fl:{ins.level}}}" if climb else f"снижаюсь до {{fla:{ins.level}}}")
            s.append(d[-1])
        elif ins.altitude_ft is not None:
            if climb:
                d.append(f"набираю {{alt:{ins.altitude_ft}}}")
            else:
                d.append(f"снижаюсь до высоты {{alt:{ins.altitude_ft}}}")
            s.append(d[-1])
        else:
            d.append("набираю" if climb else "снижаюсь")
            s.append(d[-1])

    def _contact_clause(self, ins: AtcInstruction, d: List[str], s: List[str]) -> None:
        station = ins.station
        if station and ins.freq is not None:
            d.append(f"работаю с {station} {{freq:{ins.freq}}}")
        elif station:
            d.append(f"работаю с {station}")
        elif ins.freq is not None:
            d.append(f"работаю на {{freq:{ins.freq}}}")
        else:
            d.append("работаю с указанным органом")
        s.append(d[-1])

    def _taxiways_clause(self, taxiways: Sequence[str]) -> Tuple[str, str]:
        shown: List[str] = []
        spoken: List[str] = []
        for i, name in enumerate(taxiways):
            disp, speech = taxiway_words(name)
            if i == 0:
                disp = "по " + disp
                speech = "по " + speech
            shown.append(disp)
            spoken.append(speech)
        return ", ".join(shown), ", ".join(spoken)

    def _other_forms(self, raw: str) -> Tuple[str, str]:
        if not raw:
            return "", ""
        other = spoken_callsign(raw)
        if other.number or other.kind != "raw":
            return other.label, other.speech
        return raw, raw

    def _level_bits(
        self,
        altitude_ft: Optional[int],
        level: Optional[int],
        target_ft: Optional[int],
        target_fl: Optional[int],
        *,
        climb: bool,
        passing: bool = False,
    ) -> List[str]:
        bits: List[str] = []
        prefix = "прохожу " if passing else ""
        if level is not None:
            bits.append(f"{prefix}{{fl:{int(level)}}}")
        elif altitude_ft is not None:
            bits.append(f"{prefix}{{alt:{int(altitude_ft)}}}")
        if target_fl is not None:
            bits.append(
                f"набираю {{fl:{int(target_fl)}}}" if climb else f"снижаюсь до {{fla:{int(target_fl)}}}"
            )
        elif target_ft is not None:
            bits.append(
                f"{'набираю' if climb else 'снижаюсь до высоты'} {{alt:{int(target_ft)}}}"
            )
        return bits

    def _stand_clause(self, stand: str) -> str:
        # На экране номер как есть; в речи Renderer не трогает этот кусок,
        # поэтому стоянку сразу пишем и для display. Речь стоянки собирается ниже.
        return f"стоянка {stand}"

    def _with_stand(self, body: str, stand: str) -> str:
        if stand:
            return f"{self._stand_clause(stand)}, {body}"
        return body

    def _request(self, kind: str, station: str, body: str) -> AiPhrase:
        station = " ".join(str(station or "").split())
        if station:
            template = f"{station}, {{cs}}, {body}"
        else:
            template = f"{{cs}}, {body}"
        return self._phrase(kind, template, role="request")

    def _phrase(self, kind: str, template: str, *, role: str) -> AiPhrase:
        disp, speech = self.renderer.render(template)
        speech = self._speak_stands(speech)
        return AiPhrase(disp, speech, self.callsign, kind, role=role, keys=(self.callsign,))

    def _speak_stands(self, speech: str) -> str:
        def repl(match: re.Match) -> str:
            return f"стоянка {int_to_words(int(match.group(1)))}"
        return re.sub(r"стоянка (\d+)", repl, speech)

    def _render_pair(self, display_tpl: str, speech_tpl: str) -> Tuple[str, str]:
        disp, _ = self.renderer.render(display_tpl)
        _, speech = self.renderer.render(speech_tpl)
        return disp, self._speak_stands(speech)


def enqueue_ai_phrase(
    bus: RadioBus,
    freq,
    phrase: AiPhrase,
    *,
    lat: Optional[float] = None,
    lon: Optional[float] = None,
    alt_ft: Optional[float] = None,
    duration_s: float = 0.0,
    now: Optional[float] = None,
) -> RadioTransmission:
    """Поставить готовую реплику AI в очередь эфира. Синтез сюда не входит."""
    return bus.enqueue(
        freq,
        ROLE_AI,
        phrase.callsign,
        phrase.display,
        lat=lat,
        lon=lon,
        alt_ft=alt_ft,
        duration_s=duration_s,
        now=now,
    )
