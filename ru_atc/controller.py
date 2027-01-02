"""Логика диспетчера: разрешения, передачи между органами, контроль readback и процедур."""
from __future__ import annotations

import logging
import math
import random
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple, Union

from .airspace import (
    FIELD_RADIUS_KM, Airport, Airspace, Runway, Unit, angle_diff, bearing_deg,
    com_channel_khz, com_match, haversine_km, radio_horizon_km, service_cap_km,
)
from .events import Hint, PilotMessage, Transmission
from .model import SimState
from .phases import Phase, PhaseTracker
from .phraseology.confirm import is_bare_confirmation
from .atis import AtisBoard, letter_index, render_broadcast
from .phraseology.courtesy import (
    append_clause, day_part, farewell_options, greeting_options, hour_of, insert_greeting,
    is_only_courtesy, normalize_chattiness, reply_options, PROBS,
)
from .phraseology.callsign import extract_callsign
from .phraseology.parser import ParsedMessage, parse
from .phraseology.render import Renderer
from .radio import parse_auto_tune
from .flightplan.model import FlightPlan
from .weather import Weather, weather_for

log = logging.getLogger(__name__)

Event = Union[Transmission, Hint, PilotMessage]

# Цепочки подмены отсутствующих органов (региональные аэродромы)
FALLBACK = {
    "delivery": ["delivery", "ground", "tower", "radar", "approach"],
    "ground": ["ground", "tower", "radar", "approach"],
    "tower": ["tower", "radar", "approach"],
    "radar": ["radar", "approach"],
    "approach": ["approach", "radar"],
    "departure": ["departure", "radar", "approach"],
}

GROUND_DEP_PHASES = {Phase.PARKED, Phase.PUSHBACK, Phase.STARTUP, Phase.TAXI_OUT, Phase.LINEUP}
GROUND_ARR_PHASES = {Phase.LANDING, Phase.TAXI_IN, Phase.ARRIVED}
AIRBORNE_PHASES = {Phase.TAKEOFF, Phase.CLIMB, Phase.CRUISE, Phase.DESCENT, Phase.APPROACH}

FT_PER_HPA = 27.3


def pressure_alt(s: SimState) -> float:
    return s.alt_ind_ft - (s.baro_set_hpa - 1013.25) * FT_PER_HPA


def qnh_alt(s: SimState) -> float:
    return pressure_alt(s) + (s.qnh_hpa - 1013.25) * FT_PER_HPA


@dataclass
class Clearance:
    kind: str            # "alt" | "fl"
    value: int

    def as_feet(self, qnh: float) -> float:
        return self.value * 100.0 if self.kind == "fl" else float(self.value)


@dataclass
class PendingReadback:
    items: Dict[str, object]
    t: float
    unit: Unit
    after: Optional[str] = None             # шаблон, добавляемый к "Правильно"
    after_unit: Optional[Unit] = None       # орган, на который после readback передаём
    attempts: int = 0
    reminded: bool = False
    seq: int = 0


class Controller:
    def __init__(self, cfg: Dict, airspace: Airspace, rng: Optional[random.Random] = None):
        self.cfg = cfg
        self.airspace = airspace
        self.rng = rng or random.Random()
        cs = cfg["callsign"]
        self.r = Renderer(cs["spoken"], str(cs["number"]), cfg["atc"].get("levels_digit_by_digit", False))
        fp = cfg["flight_plan"]
        self.dep: Airport = airspace.airports[fp["departure"]]
        self.arr: Airport = airspace.airports[fp["arrival"]]
        self.cruise_fl = int(fp.get("cruise_fl", 330))
        self.strict_freq = bool(cfg["atc"].get("strict_frequency", True))
        self.dep_rwy: Optional[Runway] = None
        self.arr_rwy: Optional[Runway] = None
        self.squawk: Optional[str] = None
        self.cleared: Optional[Clearance] = None
        self.flags: Dict[str, bool] = {k: False for k in (
            "clearance", "pushback", "startup", "taxi", "lineup", "takeoff", "dep_handoff",
            "acc_handoff", "descent", "arr_approach_init", "approach", "landing",
            "tower_handoff_arr", "ground_handoff_arr", "taxi_in", "squawk_ok")}
        self.controlling: Optional[Unit] = None      # орган, с которым пилот сейчас работает
        self.handoff_to: Optional[Unit] = None       # орган, куда передали
        self.pending: Optional[PendingReadback] = None
        self.last_tx: Optional[Transmission] = None
        self.last_proactive_t = -1e9
        self.warn_cooldown: Dict[str, float] = {}
        self.timers: Dict[str, float] = {}
        self.events_log: List[Event] = []
        self.tracker = PhaseTracker(
            dep_runway_hdg=lambda: self.dep_rwy.hdg if self.dep_rwy else None,
            dist_to_arrival_km=lambda s: self.arr.distance_km(s.lat, s.lon),
            cruise_ft=lambda: self.cruise_fl * 100.0,
            field_elev_ft=lambda: self.arr.elevation_ft,
        )
        self.tracker.listeners.append(self._on_phase)
        self._phase_events: List[Event] = []
        self.sim: SimState = SimState()
        self.plan: Optional[FlightPlan] = None         # план из FMC/.fms (None — только config.yaml)
        self.airlines: Dict[str, str] = dict(cfg.get("airlines") or {})
        # Позывной, названный в эфире, важнее номера рейса из FMC и config.yaml.
        self.radio_callsign: Optional[Tuple[str, str]] = None
        self.fmc_callsign: Optional[Tuple[str, str]] = None
        self._callsign_mismatches: set = set()
        self._fmc_conflict_noted = False
        self.nav = None                                 # кэш навигации X-Plane, если собран
        self.nav_radius_km = float((cfg.get("navdata") or {}).get("corridor_km") or 50)
        self.nearby = None
        self._nav_t = -1e9
        self._nav_key = None
        self.chattiness = normalize_chattiness((cfg.get("atc") or {}).get("chattiness", "normal"))
        self.auto_tune_com1 = parse_auto_tune((cfg.get("radio") or {}).get("auto_tune_com1", False))
        self._tune_khz: Optional[int] = None
        self.emergency: Optional[str] = None       # mayday | pan | radio
        self.emergency_source = ""                  # voice | squawk
        self.atis_board = AtisBoard()
        self.atis_ack: Dict[str, int] = {}
        self._atis_mismatch = ""
        self._atis_auto: Optional[tuple] = None
        # Отдельный поток: код ответчика по-прежнему берётся из self.rng.
        self.talk = random.Random()
        self.talk.setstate(self.rng.getstate())
        self._met: set = set()
        self._pilot_greet = False
        self._pilot_thanks = False
        self._pilot_goodbye = False
        # Общая очередь ВПП с AI. ``None`` — прежний цикл без секвенсера.
        self.sequencer = None
        self.player_icao_type = str((cfg.get("aircraft") or {}).get("icao_type") or "")
        self._seq_want = ""          # lineup | takeoff | landing
        self._seq_vacate_said = False
        self._seq_hold_said = False
        self._traffic_hold_said = False
        self._traffic_hold_for = ""

    # ------------------------------------------------------------------ план полёта (FMC Zibo / .fms)
    def _plan_for(self, icao: str) -> Optional[FlightPlan]:
        return self.plan if self.plan and icao in (self.plan.origin, self.plan.dest) else None

    def _forced_dep_rwy(self) -> str:
        if self.plan and self.plan.origin == self.dep.icao and self.plan.dep_rwy:
            return self.plan.dep_rwy
        fp = self.cfg["flight_plan"]
        return fp.get("departure_runway", "") if fp.get("departure") == self.dep.icao else ""

    def _forced_arr_rwy(self) -> str:
        if self.plan and self.plan.dest == self.arr.icao and self.plan.arr_rwy:
            return self.plan.arr_rwy
        fp = self.cfg["flight_plan"]
        return fp.get("arrival_runway", "") if fp.get("arrival") == self.arr.icao else ""

    def sid(self) -> Tuple[str, str]:
        if self.plan and self.plan.origin == self.dep.icao and self.plan.sid:
            return self.plan.sid, self.plan.sid_trans
        fp = self.cfg["flight_plan"]
        return (fp.get("sid") or "", "") if fp.get("departure") == self.dep.icao else ("", "")

    def star(self) -> str:
        if self.plan and self.plan.dest == self.arr.icao and self.plan.star:
            return self.plan.star
        fp = self.cfg["flight_plan"]
        return (fp.get("star") or "") if fp.get("arrival") == self.arr.icao else ""

    def approach_kind(self) -> str:
        """Тип захода для фразы: из FMC (ILS28R -> ILS, RNV24 -> RNAV), иначе по наличию ILS на ВПП."""
        from .phraseology.names import approach_type
        if self.plan and self.plan.dest == self.arr.icao and self.plan.approach:
            t = approach_type(self.plan.approach)
            if t:
                return t
        return "ILS" if (self.arr_rwy and self.arr_rwy.ils) else "RNAV"

    @staticmethod
    def _proc_tag(name: str) -> str:
        import re as _re
        return f"{{proc:{name}}}" if _re.fullmatch(r"[A-Z]{2,5}\d[A-Z]?", name or "") else name

    def _make_airport(self, icao: str, pos, rwy: str) -> Optional[Airport]:
        """Аэродром, которого нет в data/airports.yaml.

        Сначала apt.dat из кэша X-Plane (частоты и ВПП). Если кэша нет — минимальная
        запись по координатам из .fms, и только когда точку накрывает сектор.
        """
        nav = getattr(self, "nav", None)
        if nav is not None:
            from .navdata.overlay import airport_from_cache, norm_rwy
            built = airport_from_cache(nav, icao)
            if built is not None:
                if rwy and built.runway(norm_rwy(rwy)) is None and built.runway(rwy) is None:
                    try:
                        hdg = (int(str(rwy)[:2]) * 10) % 360 or 360
                    except ValueError:
                        hdg = 0.0
                    built.runways.append(Runway(str(rwy), float(hdg)))
                if built.units or self.airspace.sector_at(built.lat, built.lon):
                    self.airspace.airports[icao] = built
                    return built
        if not pos or not rwy:
            return None
        lat, lon = pos[0], pos[1]
        elev = pos[2] if len(pos) > 2 else 0.0
        if not self.airspace.sector_at(lat, lon):
            return None
        try:
            hdg = (int(rwy[:2]) * 10) % 360 or 360
        except ValueError:
            return None
        ap = Airport(icao=icao, name=icao, name_gen=icao, lat=lat, lon=lon, elevation_ft=float(elev or 0),
                     transition_altitude_ft=10000, transition_levels=[{"qnh_min": 0, "fl": 110}],
                     squawk_range=("2000", "2077"), initial_climb={"alt_ft": 5000},
                     runways=[Runway(rwy, float(hdg))], units={},
                     preferred_departure=[rwy], preferred_arrival=[rwy])
        self.airspace.airports[icao] = ap
        return ap

    def apply_plan(self, plan: Optional[FlightPlan]) -> List[str]:
        """Принять план из FMC. Возвращает сообщения для окна. Без плана — работаем по config.yaml."""
        msgs: List[str] = []
        if plan is None or plan.is_empty():
            return msgs
        self.plan = plan
        on_ground_dep = self.phase in GROUND_DEP_PHASES and not self.flags["takeoff"]
        # аэродром вылета — только пока не взлетели
        if plan.origin and plan.origin != self.dep.icao and on_ground_dep:
            ap = self.airspace.airports.get(plan.origin) or self._make_airport(plan.origin, plan.origin_pos, plan.dep_rwy)
            if ap:
                self.dep, self.dep_rwy = ap, None
                msgs.append(f"Аэродром вылета из FMC: {ap.icao}")
            else:
                msgs.append(f"Аэродрома {plan.origin} нет в data/airports.yaml — вылет остаётся {self.dep.icao}")
        if plan.dest and plan.dest != self.arr.icao and not self.flags["approach"]:
            ap = self.airspace.airports.get(plan.dest) or self._make_airport(plan.dest, plan.dest_pos, plan.arr_rwy)
            if ap:
                self.arr, self.arr_rwy = ap, None
                msgs.append(f"Аэродром назначения из FMC: {ap.icao}")
            else:
                msgs.append(f"Аэродрома {plan.dest} нет в data/airports.yaml — назначение остаётся {self.arr.icao}")
        if plan.dep_rwy and plan.origin == self.dep.icao and on_ground_dep:
            rw = self.dep.runway(plan.dep_rwy)
            if rw is None:
                msgs.append(f"ВПП {plan.dep_rwy} из FMC нет у {self.dep.icao} в airports.yaml")
            elif self.dep_rwy is None or rw.id != self.dep_rwy.id:
                if self.flags["clearance"] and self.dep_rwy is not None:
                    msgs.append(f"ВПП в FMC сменилась на {rw.id} после выдачи разрешения — запросите разрешение повторно")
                self.dep_rwy = rw
        if plan.arr_rwy and plan.dest == self.arr.icao and not self.flags["approach"]:
            rw = self.arr.runway(plan.arr_rwy)
            if rw is None:
                msgs.append(f"ВПП {plan.arr_rwy} из FMC нет у {self.arr.icao} в airports.yaml")
            else:
                self.arr_rwy = rw
        if plan.cruise_fl and plan.cruise_fl != self.cruise_fl:
            self.cruise_fl = int(plan.cruise_fl)
        if plan.flight_no and self.cfg.get("flight_plan_import", {}).get("callsign_from_fmc", True):
            self._callsign_from_flight_no(plan.flight_no, msgs)
        return msgs

    def _callsign_from_flight_no(self, flt: str, msgs: List[str]) -> None:
        import re as _re
        m = _re.match(r"^([A-Z]{3})(\d{1,4}[A-Z]?)$", flt.upper())
        if not m or m.group(1) not in self.airlines:
            return
        spoken, num = self.airlines[m.group(1)], m.group(2).lstrip("0") or "0"
        self.fmc_callsign = (spoken, num)
        if self.radio_callsign:
            # Первая передача в эфире уже задала позывной — FMC его не переписывает.
            if (spoken, num) != self.radio_callsign and not self._fmc_conflict_noted:
                self._fmc_conflict_noted = True
                msgs.append(f"В FMC рейс {flt} ({spoken} {num}), в эфире принят {self.r.callsign}")
            return
        if (self.r.cs_spoken, self.r.cs_number) != (spoken, num):
            self.r.cs_spoken, self.r.cs_number = spoken, num
            msgs.append(f"Позывной из FMC ({flt}): {spoken} {num}")

    def dist_to_go_km(self, s: SimState) -> float:
        """Остаток пути до аэродрома назначения: по точкам маршрута FMC (если есть координаты), иначе по прямой."""
        direct = self.arr.distance_km(s.lat, s.lon)
        if not self.plan or self.plan.dest != self.arr.icao:
            return direct
        pts = [(w.lat, w.lon) for w in self.plan.waypoints if w.has_pos]
        if len(pts) < 2:
            # Нет координат точек — остаток из FMS Zibo (dist_dest, м. мили), он длиннее прямой.
            if self.plan.dist_dest_nm:
                return max(direct, self.plan.dist_dest_nm * 1.852)
            return direct
        pts.append((self.arr.lat, self.arr.lon))
        i = min(range(len(pts) - 1), key=lambda k: haversine_km(s.lat, s.lon, *pts[k]))
        a, b = pts[i], pts[i + 1]
        # если ближайшая точка уже пройдена (следующая ближе, чем отрезок) — идём к следующей
        if haversine_km(s.lat, s.lon, *b) < haversine_km(a[0], a[1], *b):
            i += 1
        rest = haversine_km(s.lat, s.lon, *pts[i]) + sum(haversine_km(*pts[k], *pts[k + 1]) for k in range(i, len(pts) - 1))
        return max(direct, rest)

    # ------------------------------------------------------------------ helpers
    @property
    def phase(self) -> Phase:
        return self.tracker.phase

    def unit_of(self, ap: Airport, t: str, s: Optional[SimState] = None) -> Unit:
        for tt in FALLBACK.get(t, [t]):
            u = ap.unit(tt)
            if u:
                return u
        sec = self.airspace.sector_at(ap.lat, ap.lon)
        if sec:
            return sec.unit()
        raise RuntimeError(f"Нет ни одного органа ОВД для {ap.icao}")

    def sector_unit(self, s: SimState) -> Optional[Unit]:
        sec = self.airspace.sector_at(s.lat, s.lon, s.alt_msl_ft)
        return sec.unit() if sec else None

    def dep_terminal_unit(self) -> Optional[Unit]:
        # Выход (DEP из apt.dat), если данные его дали; иначе Круг, затем Подход.
        return self.dep.unit("departure") or self.dep.unit("radar") or self.dep.unit("approach")

    def arr_terminal_units(self) -> List[Unit]:
        return [u for u in (self.arr.unit("approach"), self.arr.unit("radar")) if u]

    def terminal_fl(self, ap: Airport) -> int:
        return 150 if ap.transition_altitude_ft >= 10000 else 100

    def initial_clearance(self) -> Clearance:
        ic = self.dep.initial_climb or {}
        if "fl" in ic:
            return Clearance("fl", int(ic["fl"]))
        return Clearance("alt", int(ic.get("alt_ft", 5000)))

    def wind_tag(self, s: SimState) -> str:
        ms = int(round(s.wind_kt / 1.943844))
        d = int(round(s.wind_dir / 10.0) * 10) % 360 or 360
        return f"{{wind:{d}/{ms}}}"

    def qnh(self, s: SimState) -> int:
        return int(round(s.qnh_hpa))

    def same_unit(self, a: Optional[Unit], b: Optional[Unit]) -> bool:
        return bool(a and b and a.khz == b.khz and a.callsign == b.callsign)

    def tx(self, unit: Unit, template: str, s: SimState, kind: str = "atc",
           readback: Optional[Dict[str, object]] = None, after: Optional[str] = None,
           after_unit: Optional[Unit] = None, decorate: bool = True) -> Transmission:
        # Позывной борта — первым, затем позывной органа (стандартный порядок ФАП).
        # Приветствие и прощание дописываются вокруг шаблона и не меняют readback.
        if decorate and kind == "atc" and unit.type != "atis":
            template = self._append_atis(unit, template, s)
        if decorate:
            template = self._decorate(unit, template, s, kind)
        disp, speech = self.r.render(template)
        t = Transmission(unit=unit, display=disp, speech=speech, t=s.t, kind=kind)
        if readback:
            self._seq = getattr(self, "_seq", 0) + 1
            self.pending = PendingReadback(items=readback, t=s.t, unit=unit, after=after,
                                           after_unit=after_unit, seq=self._seq)
        self.last_tx = t
        self.events_log.append(t)
        return t

    def hint(self, key: str, text: str, s: SimState, cooldown: float = 90.0) -> Optional[Hint]:
        last = self.warn_cooldown.get(key, -1e9)
        if s.t - last < cooldown:
            return None
        self.warn_cooldown[key] = s.t
        h = Hint(text=text, t=s.t, key=key)
        self.events_log.append(h)
        return h

    def cooldown_ok(self, key: str, s: SimState, cooldown: float) -> bool:
        last = self.warn_cooldown.get(key, -1e9)
        if s.t - last < cooldown:
            return False
        self.warn_cooldown[key] = s.t
        return True

    def handoff_template(self, unit: Unit) -> str:
        return f"работайте с {unit.callsign} {{freq:{unit.freq}}}"

    def _set_handoff(self, unit: Optional[Unit]) -> None:
        self.handoff_to = unit
        if unit is not None and self.auto_tune_com1:
            khz = int(unit.khz)
            if khz > 0:
                self._tune_khz = khz

    def take_tune(self) -> Optional[int]:
        """Частота COM1, которую надо поставить после передачи. Один раз."""
        khz = self._tune_khz
        self._tune_khz = None
        return khz

    # ------------------------------------------------------------------ АТИС
    _SKIP_ATIS = (
        "повторите", "неправильно", "подтвердите", "остановитесь", "не разреш",
        "прекратите", "уходите", "не наблюдаю", "информац",
    )

    def _xplane_dir(self) -> str:
        nav = str((self.cfg.get("navdata") or {}).get("xplane_path") or "")
        imported = str((self.cfg.get("flight_plan_import") or {}).get("xplane_path") or "")
        return nav or imported

    def _atis_mhz(self, ap: Airport) -> Optional[float]:
        nav = getattr(self, "nav", None)
        if nav is not None:
            try:
                comms = nav.comms(ap.icao)
            except Exception:
                comms = {}
            if comms.get("atis"):
                return float(comms["atis"][0])
        return ap.atis_mhz

    def _position_known(self, s: SimState) -> bool:
        # (0, 0) — данные ещё не пришли, это не точка в Гвинейском заливе.
        return abs(s.lat) > 0.5 or abs(s.lon) > 0.5

    def _active_field(self, s: SimState) -> Optional[Airport]:
        """Аэродром, на котором стоит борт: ближайший в пределах лётного поля, на земле.

        Пока широты нет, это аэродром плана (вылет на земле и в наборе, иначе назначение).
        В воздухе одного «текущего» поля нет: станция слышна по радиовидимости.
        """
        if self._position_known(s) and s.on_ground:
            ap, dist = self.airspace.nearest_airport(s.lat, s.lon)
            if ap is not None and dist <= FIELD_RADIUS_KM:
                return ap
            return None
        if not self._position_known(s):
            if self.phase in GROUND_DEP_PHASES or self.phase in (Phase.TAKEOFF, Phase.CLIMB):
                return self.dep
            if s.on_ground:
                return self.arr if self.phase in GROUND_ARR_PHASES else self.dep
        return None

    def _control_covers(self, s: SimState, unit: Unit) -> bool:
        if not self._position_known(s):
            return True
        for sec in self.airspace.sectors:
            if sec.id != unit.sector_id:
                continue
            if sec.covers_alt(s.alt_msl_ft) and sec.bbox_hits(s.lat, s.lon) and sec.contains(s.lat, s.lon):
                return True
        return False

    def _receivable(self, s: SimState, unit: Unit) -> bool:
        """Слышен ли орган с места самолёта.

        На земле в пределах 15 км от аэродрома отвечают только его органы.
        Чужой АТИС и чужая вышка молчат, даже если частота совпала.
        У поля без своих органов (региональный) на земле остаётся сектор РЦ.
        В воздухе предел — меньшее из радиовидимости и потолка зоны: руление 40 км,
        деливери 50, вышка и АТИС 60, круг 80, подход 120. Радиус подхода больше
        потолка зону расширяет, меньший — не сужает. Сектор РЦ слышен внутри полигона.
        """
        field = self._active_field(s)
        if field is not None:
            if unit.airport == field.icao:
                return True
            if unit.type == "control" and not field.units:
                return self._control_covers(s, unit)
            return False
        if unit.type == "control":
            return self._control_covers(s, unit)
        if not unit.airport or unit.airport not in self.airspace.airports:
            return False
        ap = self.airspace.airports[unit.airport]
        if not self._position_known(s):
            return unit.airport in (self.dep.icao, self.arr.icao)
        dist = ap.distance_km(s.lat, s.lon)
        limit = min(radio_horizon_km(s.agl_ft), service_cap_km(unit.type, ap.approach_radius_km))
        return dist <= limit

    def _atis_hits(self, s: SimState) -> List[Airport]:
        if not s.com1_khz:
            return []
        hits: List[Airport] = []
        seen = set()
        for ap in self.airspace.airports.values():
            mhz = self._atis_mhz(ap)
            if mhz and com_match(mhz, s.com1_khz):
                hits.append(ap)
                seen.add(ap.icao)
        nav = getattr(self, "nav", None)
        if nav is not None:
            try:
                code = nav.atis_icao(s.com1_khz)
            except Exception:
                code = None
            if code and code not in seen:
                ap = self.airspace.airports.get(code)
                if ap is not None:
                    hits.append(ap)
        return hits

    def _atis_receivable(self, s: SimState, ap: Airport) -> bool:
        field = self._active_field(s)
        if field is not None:
            return ap.icao == field.icao
        if not self._position_known(s):
            return ap.icao in (self.dep.icao, self.arr.icao)
        dist = ap.distance_km(s.lat, s.lon)
        limit = min(radio_horizon_km(s.agl_ft), service_cap_km("atis", ap.approach_radius_km))
        return dist <= limit

    def _airport_on_atis(self, s: SimState) -> Optional[Airport]:
        """АТИС на частоте COM1, если его отсюда слышно. Чужое поле на стоянке — нет."""
        hits = [ap for ap in self._atis_hits(s) if self._atis_receivable(s, ap)]
        if not hits:
            return None
        field = self._active_field(s)
        if field is not None:
            for ap in hits:
                if ap.icao == field.icao:
                    return ap
        if not self._position_known(s):
            return hits[0]
        return min(hits, key=lambda ap: ap.distance_km(s.lat, s.lon))

    def _atis_context(self, unit: Optional[Unit]) -> Airport:
        if unit and unit.airport and unit.airport in self.airspace.airports:
            return self.airspace.airports[unit.airport]
        if self.phase in GROUND_DEP_PHASES or self.phase in (Phase.TAKEOFF, Phase.CLIMB):
            return self.dep
        return self.arr

    def _weather_at(self, ap: Airport, s: SimState) -> Weather:
        return weather_for(s, ap.icao, ap.distance_km(s.lat, s.lon), self._xplane_dir())

    def _atis_content(self, ap: Airport, wx, s: SimState) -> str:
        """Текст сводки без буквы: буква меняется, только если меняются эти слова или час."""
        disp, _speech = render_broadcast(ap, wx, "", self._runway_for_atis(ap, s), mode="weather")
        return disp

    def _atis_letter(self, s: SimState, ap: Optional[Airport]):
        if ap is None:
            return None
        wx = self._weather_at(ap, s)
        if not wx.usable():
            return None
        hour, _source = hour_of(getattr(s, "local_time_sec", None))
        content = self._atis_content(ap, wx, s)
        return self.atis_board.current(ap.icao, wx, hour, content=content), wx

    def _observe_atis_report(self, msg: ParsedMessage, s: SimState, unit: Optional[Unit]) -> None:
        word = msg.slots.get("atis") if msg.slots else None
        if not word:
            return
        ap = self._airport_on_atis(s) or self._atis_context(unit)
        got = self._atis_letter(s, ap)
        if not got:
            return
        (index, current), _wx = got
        heard = letter_index(str(word))
        if heard is None:
            return
        if heard == index:
            self.atis_ack[ap.icao] = index
            self._atis_mismatch = ""
        else:
            self.atis_ack.pop(ap.icao, None)
            shown = str(word)[:1].upper() + str(word)[1:]
            self._atis_mismatch = f"информация {current}, не {shown}"

    def _append_atis(self, unit: Unit, template: str, s: SimState) -> str:
        if self.emergency or any(word in template for word in self._SKIP_ATIS):
            return template
        if self._atis_mismatch:
            text = ", " + self._atis_mismatch
            self._atis_mismatch = ""
            return template + text
        ap = self._atis_context(unit)
        got = self._atis_letter(s, ap)
        if not got:
            return template
        (index, word), _wx = got
        if self.atis_ack.get(ap.icao) == index:
            return template
        return template + f", информация {word}"

    def _atis_unit(self, ap: Airport) -> Unit:
        mhz = self._atis_mhz(ap) or 0.0
        return Unit("atis", f"{ap.name}-АТИС", float(mhz), airport=ap.icao, source="atis")

    def _runway_for_atis(self, ap: Airport, s: SimState) -> str:
        if ap is self.dep and self.dep_rwy:
            return self.dep_rwy.id
        if ap is self.arr and self.arr_rwy:
            return self.arr_rwy.id
        if not ap.runways:
            return ""
        try:
            return ap.select_runway(s.wind_dir, s.wind_kt, arrival=ap is self.arr).id
        except Exception:
            return ap.runways[0].id

    def _play_atis(self, ap: Optional[Airport], s: SimState, force: bool = False) -> Optional[Transmission]:
        if ap is None:
            return None
        got = self._atis_letter(s, ap)
        if not got:
            if not force:
                return None
            unit = self._atis_unit(ap)
            text = f"{ap.name}, АТИС. Фактической погоды нет."
            t = Transmission(unit, text, text, s.t, "atis")
            self.events_log.append(t)
            return t
        (index, word), wx = got
        key = (ap.icao, index)
        if not force and self._atis_auto and self._atis_auto[0] == key and s.t - self._atis_auto[1] < 180:
            return None
        self._atis_auto = (key, s.t)
        disp, speech = render_broadcast(ap, wx, word, self._runway_for_atis(ap, s))
        t = Transmission(self._atis_unit(ap), disp, speech, s.t, "atis")
        self.events_log.append(t)
        return t

    def _maybe_auto_atis(self, s: SimState) -> Optional[Transmission]:
        return self._play_atis(self._airport_on_atis(s), s, force=False)

    def set_cleared(self, c: Clearance) -> None:
        self.cleared = c

    def clr_tag(self, c: Clearance, verb: str = "набирайте") -> str:
        if c.kind == "fl":
            if verb == "снижайтесь":
                return f"снижайтесь до {{fla:{c.value}}}"
            return f"{verb} {{fl:{c.value}}}"
        return f"{verb} {{alt:{c.value}}}"

    def clr_items(self, c: Clearance) -> Dict[str, object]:
        return {"level": c.value} if c.kind == "fl" else {"alt_ft": c.value}

    # ------------------------------------------------------------------ фазы
    def _on_phase(self, old: Phase, new: Phase, s: SimState) -> None:
        self._phase_events.append(Hint(text=f"Фаза: {old.value} → {new.value}", t=s.t, key="phase"))
        if new == Phase.TAKEOFF and old in (Phase.TAXI_OUT, Phase.LINEUP):
            self.timers["takeoff_t"] = s.t
        if new == Phase.CLIMB and old == Phase.APPROACH:
            # уход на второй круг
            self.flags["landing"] = False
            self.flags["approach"] = False
            self.flags["tower_handoff_arr"] = False
            self._seq_want = ""
            self._seq_vacate_said = False
            seq = self.sequencer
            if seq is not None:
                seq.leave_queue("player")
        if new in (Phase.LANDING,) and old == Phase.APPROACH:
            self._seq_vacate_said = False
        if new in (Phase.CLIMB, Phase.TAKEOFF) and old in (Phase.LINEUP, Phase.TAKEOFF, Phase.TAXI_OUT):
            seq = self.sequencer
            if seq is not None:
                seq.leave_queue("player")

    # ------------------------------------------------------------------ основной цикл
    def update(self, s: SimState) -> List[Event]:
        self.sim = s
        out: List[Event] = []
        self.tracker.update(s)
        out += self._phase_events
        self._phase_events = []
        if not s.connected:
            return out
        self._observe_sequence(s)
        out += [e for e in self._proactive(s) if e]
        out += [e for e in self._monitor(s) if e]
        atis = self._maybe_auto_atis(s)
        if atis:
            out.append(atis)
        return out

    # ------------------------------------------------------------------ сообщения пилота
    def _freq_list(self, ap: Airport) -> str:
        parts = []
        for unit in ap.units.values():
            extra = ""
            if unit.aliases:
                extra = " (также " + ", ".join(f"{alias:.3f}" for alias in unit.aliases) + ")"
            parts.append(f"{unit.callsign} {unit.freq:.3f}{extra}")
        if ap.atis_mhz:
            parts.append(f"{ap.name}-АТИС {ap.atis_mhz:.3f}")
        return "; ".join(parts) if parts else "органов нет"

    def _where_text(self, s: SimState) -> str:
        field = self._active_field(s)
        if field is not None and self._position_known(s):
            # «у» требует родительного: Жуковского, Воронежа. Несклоняемые имена те же.
            return f"Вы у {field.name_gen} ({field.icao})"
        if not self._position_known(s):
            ap = self.dep if self.phase in GROUND_DEP_PHASES or self.phase in (Phase.TAKEOFF, Phase.CLIMB) else self.arr
            return f"Положение самолёта ещё не пришло, аэродром по плану — {ap.name} ({ap.icao})"
        ap, dist = self.airspace.nearest_airport(s.lat, s.lon)
        if ap is None:
            return ""
        return f"Ближайший аэродром {ap.name} ({ap.icao}), {dist:.0f} км"

    def _hint_airport(self, s: SimState) -> Airport:
        field = self._active_field(s)
        if field is not None:
            return field
        if self.phase in GROUND_DEP_PHASES or self.phase in (Phase.TAKEOFF, Phase.CLIMB):
            return self.dep
        return self.arr

    def _owners(self, khz: int) -> List[Unit]:
        found: List[Unit] = []
        for unit in self.airspace.units_on_freq(khz):
            found.append(unit)
        for ap in self._atis_hits(SimState(com1_khz=khz)):
            found.append(self._atis_unit(ap))
        return found

    def _nofreq_text(self, s: SimState) -> str:
        mhz = f"{s.com1_khz / 1000:.3f}"
        if self.nav is None:
            return (f"На частоте {mhz} никто не отвечает "
                    f"(нет органа ОВД в data/airports.yaml / airspace.yaml)")
        ap = self._hint_airport(s)
        far = []
        for unit in self._owners(s.com1_khz):
            if unit.type == "atis":
                owner_ap = self.airspace.airports.get(unit.airport or "")
                heard = owner_ap is not None and self._atis_receivable(s, owner_ap)
            else:
                heard = self._receivable(s, unit)
            if heard:
                continue
            # Чужой сектор на той же цифре (заглушка 128.300 южнее Москвы) — не наш РЦ.
            if unit.type == "control" and self._position_known(s) and not self._control_covers(s, unit):
                continue
            far.append(f"{unit.callsign} {unit.freq:.3f} отсюда не слышно")
        where = self._where_text(s)
        tail = f"Частоты взяты из навигационных данных X-Plane. {ap.icao}: {self._freq_list(ap)}"
        head = f"На частоте {mhz} никто не отвечает."
        bits = [head]
        if where:
            bits.append(where + ".")
        if far:
            bits.append(" ".join(dict.fromkeys(far)) + ".")
        bits.append(tail)
        return " ".join(bits)

    def _nofreq_diag(self, s: SimState) -> str:
        """Одна строка в окно, когда на частоте никто не ответил.

        Сырое значение COM1, канал, точка, ближайший аэродром, земля и высота,
        и по каждой станции на этом канале — почему она не выбрана.
        """
        channel = com_channel_khz(int(s.com1_khz or 0))
        near = ""
        if self._position_known(s):
            ap, dist = self.airspace.nearest_airport(s.lat, s.lon)
            if ap is not None:
                near = f"{ap.icao} {dist:.1f} км"
        else:
            near = "нет"
        bits = [
            f"COM1 raw={getattr(s, 'com1_reported', 0):g} norm={int(s.com1_khz)} ch={channel}",
            f"точка {s.lat:.5f} {s.lon:.5f}",
            f"ближайший {near or '-'}",
            f"земля {int(bool(s.on_ground))} AGL {s.agl_ft:.0f} ft",
            f"strict {int(bool(self.strict_freq))}",
        ]
        notes = []
        seen = set()
        # Сначала те, кто реально на канале (включая АТИС), потом органы своего поля,
        # чтобы в восьми строках было видно и «совпал, не слышно», и чужую частоту Деливери.
        pool: List[Unit] = list(self._owners(s.com1_khz))
        field = self._active_field(s) or self._hint_airport(s)
        if field is not None:
            pool.extend(field.units.values())
        for unit in pool:
            if id(unit) in seen:
                continue
            seen.add(id(unit))
            matched = unit.matches_khz(s.com1_khz)
            heard = self._receivable(s, unit)
            if matched and heard:
                why = "совпал и слышно"
            elif matched:
                why = "совпал, не слышно"
            else:
                why = "канал не совпал"
            alias = ""
            if unit.aliases:
                alias = "+" + ",".join(f"{item:.3f}" for item in unit.aliases)
            notes.append(f"{unit.callsign} {unit.freq:.3f}{alias}: {why}")
            if len(notes) >= 8:
                break
        return " | ".join(bits) + " || " + ("; ".join(notes) if notes else "кандидатов нет")

    def _wrong_station_text(self, tuned: Unit, wanted: Unit) -> str:
        extra = ""
        if wanted.aliases:
            extra = " (также " + ", ".join(f"{alias:.3f}" for alias in wanted.aliases) + ")"
        return (f"Вы на частоте {tuned.callsign}, {wanted.callsign} — {wanted.freq:.3f}{extra}.")

    def _candidates(self, s: SimState) -> List[Unit]:
        """Органы на канале COM1, которых отсюда слышно.

        Сначала общий поиск, затем органы текущего поля напрямую: подсказка
        перечисляет именно их, и выход на связь не должен их пропустить.
        """
        found: List[Unit] = []
        seen = set()
        for unit in self.airspace.units_on_freq(s.com1_khz):
            if not self._receivable(s, unit):
                continue
            found.append(unit)
            seen.add(id(unit))
        field = self._active_field(s)
        if field is not None:
            for unit in field.units.values():
                if id(unit) in seen or not unit.matches_khz(s.com1_khz):
                    continue
                if not self._receivable(s, unit):
                    continue
                found.append(unit)
        return found

    def _pick_candidate(self, cands: List[Unit], s: SimState, needed: Optional[Unit]) -> Optional[Unit]:
        if not cands:
            return None
        tuned = com_channel_khz(s.com1_khz)
        primary = [c for c in cands if com_channel_khz(c.khz) == tuned]
        if primary:
            cands = primary
        field = self._active_field(s)
        if field is not None:
            local = [c for c in cands if c.airport == field.icao]
            if local:
                cands = local
        # приоритет: нужный орган, текущий/передающий, аэродромы плана, сектор, ближайший
        for pref in (needed, self.handoff_to, self.controlling):
            for c in cands:
                if self.same_unit(c, pref):
                    return c
        sec = self.airspace.sector_at(s.lat, s.lon, s.alt_msl_ft)
        relevant_ap = self.dep.icao if self.phase in GROUND_DEP_PHASES or self.phase in (Phase.TAKEOFF, Phase.CLIMB) else self.arr.icao
        if field is not None:
            relevant_ap = field.icao
        for c in cands:
            if c.airport == relevant_ap:
                return c
        for c in cands:
            if c.airport in (self.dep.icao, self.arr.icao):
                return c
        for c in cands:
            if sec and c.sector_id == sec.id:
                return c

        def dist(u: Unit) -> float:
            if u.airport and u.airport in self.airspace.airports:
                return self.airspace.airports[u.airport].distance_km(s.lat, s.lon)
            return 0.0 if (sec and u.sector_id == sec.id) else 500.0
        return min(cands, key=dist)

    def responding_unit(self, s: SimState, needed: Optional[Unit]) -> Optional[Unit]:
        on_freq = self._pick_candidate(self._candidates(s), s, needed)
        if self.strict_freq:
            return on_freq
        # Проверка выключена. Просьба с известным органом («прошу разрешение»,
        # «руление») и уже открытый сеанс идут без оглядки на COM1, как раньше.
        # Первый выход на связь такого органа не имеет: иначе «здравствуйте»
        # на частоте Деливери оставалось без ответа, хотя станция в подсказке была.
        if needed is not None or self.controlling is not None:
            return needed or self.controlling
        return on_freq

    # Адрес станции, не кусок другой фразы: «подхожу» — не Подход, «второй круг» — не Круг,
    # «предварительном старте» — не Старт. Окончания падежа остаются (подхода, кругу, старте).
    _ROLE_WORDS = (
        ("delivery", re.compile(r"деливери")),
        ("ground", re.compile(r"рулени\w*|перрон(?:а|у|ом|е)?\b")),
        ("tower", re.compile(
            r"вышк\w*|башн\w*"
            r"|(?<!предварительном )(?<!предварительный )(?<!предварительного )"
            r"(?<!исполнительном )(?<!исполнительный )(?<!исполнительного )"
            r"\bстарт(?:а|у|ом|е)?\b")),
        ("radar", re.compile(r"(?<!второй )\bкруг(?:а|у|ом|е)?\b")),
        ("approach", re.compile(r"\bподход(?:а|у|ом|е)?\b")),
        ("departure", re.compile(r"\bвыход(?:а|у|ом|е)?\b")),
        ("atis", re.compile(r"\bатис\b")),
        ("control", re.compile(r"\bконтрол(?:ь|я|ю|ем|е)?\b")),
    )
    # Эти намерения не сверяем со службой: повтор, буква АТИС, бедствие, запрос сводки.
    _ROLE_SKIP_INTENTS = frozenset({
        "wilco", "readback", "say_again", "atis_ack", "request_atis", "request_weather",
        "emergency_mayday", "emergency_pan", "emergency_cancel", "going_around",
    })

    def _spoken_role(self, norm: str) -> Optional[str]:
        """Первая названная служба. Нет слова — частоту не с чем сверять."""
        hits = []
        for role, pat in self._ROLE_WORDS:
            match = pat.search(norm or "")
            if match:
                hits.append((match.start(), role))
        if not hits:
            return None
        hits.sort()
        return hits[0][1]

    def _addressed_role(self, msg: ParsedMessage) -> Optional[str]:
        """Служба, к которой пилот обращается. «Условия выхода» — не вызов Выхода."""
        if msg.intent in self._ROLE_SKIP_INTENTS:
            return None
        spoken = self._spoken_role(msg.norm)
        if spoken == "departure" and msg.intent == "request_clearance":
            return None
        return spoken

    def needed_unit(self, msg: ParsedMessage, s: SimState) -> Optional[Unit]:
        it = msg.intent
        ap = self.dep if self.phase in GROUND_DEP_PHASES else self.arr
        if it == "request_clearance":
            return self.unit_of(self.dep, "delivery")
        if it == "request_taxi" and self.phase in GROUND_ARR_PHASES:
            return self.unit_of(self.arr, "ground")
        if it in ("request_pushback", "request_startup", "request_push_start", "request_taxi"):
            return self.unit_of(self.dep, "ground")
        if it in ("request_lineup", "ready_departure"):
            return self.unit_of(self.dep, "tower")
        if it in ("request_landing",):
            return self.unit_of(self.arr, "tower")
        if it in ("request_taxi_in",):
            return self.unit_of(self.arr, "ground")
        if it == "runway_vacated":
            return None
        return None

    def _callsign_origin(self) -> str:
        if self.radio_callsign:
            return "эфир"
        if self.fmc_callsign:
            return "FMC"
        return "config"

    def _adopt_callsign(self, msg: ParsedMessage, out: List[Event], s: SimState) -> None:
        """Первый названный в эфире позывной заменяет config и FMC. Дальше другой — только в журнал."""
        heard = extract_callsign(msg.norm, self.airlines)
        if heard:
            msg.callsign = heard
        hit = msg.callsign
        if not hit:
            return
        new = (hit.spoken, hit.number)
        if self.radio_callsign is None:
            self.radio_callsign = new
            old = f"{self.r.cs_spoken} {self.r.cs_number}".strip()
            self.r.cs_spoken, self.r.cs_number = new
            if old == hit.label:
                text = f"Позывной по эфиру: {hit.label}"
            else:
                text = f"Позывной по эфиру: {hit.label} (раньше {old})"
            log.info(text)
            out.append(Hint(text=text, t=s.t, key="callsign"))
            return
        if new == self.radio_callsign:
            return
        if new in self._callsign_mismatches:
            return
        self._callsign_mismatches.add(new)
        text = f"В эфире назван {hit.label}, продолжаем {self.r.callsign}"
        log.info(text)
        out.append(Hint(text=text, t=s.t, key="callsign"))

    def on_pilot(self, text: str, s: Optional[SimState] = None) -> List[Event]:
        s = s or self.sim
        msg = parse(text)
        out: List[Event] = []
        needed = self.needed_unit(msg, s)
        unit = self.responding_unit(s, needed)
        pm = PilotMessage(text=text, norm=msg.norm, intent=msg.intent, t=s.t, unit=unit)
        out.append(pm)
        self.events_log.append(pm)
        # До проверки «это только приветствие»: позывной в этой фразе уже наш.
        self._adopt_callsign(msg, out, s)
        self._pilot_greet = bool(msg.greet)
        self._pilot_thanks = bool(msg.thanks)
        self._pilot_goodbye = bool(msg.goodbye)
        try:
            if unit is None and msg.intent in ("emergency_mayday", "emergency_pan", "emergency_cancel"):
                unit = self._emergency_unit(s)
            if unit is None:
                atis_ap = self._airport_on_atis(s)
                if atis_ap and (msg.intent in ("request_atis", "atis_ack", "check_in", "wilco")
                                or msg.slots.get("atis") or "атис" in msg.norm):
                    unit = self._atis_unit(atis_ap)
                else:
                    # На пустой частоте букву плана не закрываем: «информация Альфа»
                    # на 128.300 со стоянки UUEE не должна гасить напоминание Шереметьево.
                    out.append(Hint(text=self._nofreq_text(s), t=s.t, key="nofreq"))
                    # Одна диагностика на канал, не на каждую передачу: иначе окно
                    # забивается одной и той же строкой COM1 raw=...
                    if self.cooldown_ok(f"nofreq_diag:{int(s.com1_khz)}", s, 45):
                        diag = self._nofreq_diag(s)
                        log.info("Частота: %s", diag)
                        out.append(Hint(text=diag, t=s.t, key="nofreq_diag"))
                    return out
            spoken = self._addressed_role(msg)
            if spoken and spoken != unit.type and unit.type != "atis":
                field = self._active_field(s) or (
                    self.airspace.airports.get(unit.airport) if unit.airport else None)
                wanted = field.unit(spoken) if field is not None else None
                if wanted is not None and not self.same_unit(wanted, unit):
                    out.append(Hint(text=self._wrong_station_text(unit, wanted), t=s.t, key="wrong_station"))
                    return out
            if unit.type == "atis" and msg.slots.get("atis") and msg.intent in (
                    "unknown", "check_in", "wilco", "readback"):
                msg.intent = "atis_ack"
            self._observe_atis_report(msg, s, unit)
            if msg.intent in ("emergency_mayday", "emergency_pan", "emergency_cancel") or (
                    self.emergency and self._emergency_report(msg)):
                res = self._handle_emergency(msg, s, unit)
                if res:
                    out.append(res)
                return out
            # «спасибо» не прячет посторонние слова: иначе мусор не дойдёт до readback.
            # Лишнее слово распознавателя («север») не отменяет выход на связь,
            # если позывной уже узнан. Без позывного «добрый день абракадабра» по-прежнему «повторите».
            if (msg.greet or msg.farewell) and msg.intent in ("farewell", "check_in") \
                    and "wilco" not in msg.intents and not msg.slots and "на связи" not in msg.norm \
                    and not msg.callsign and not self._pure_courtesy(msg, unit):
                msg.intent = "unknown"
            # 1) readback. Ключи считаем до смены органа: автонастройка COM1
            # уже могла перенести пилота на новую частоту, а повтор ещё за старым.
            rel_keys = {"level": ("level", "target_level"), "alt_ft": ("alt_ft", "target_alt_ft"),
                        "squawk": ("squawk",), "freq": ("freq",), "runway": ("runway",), "qnh": ("qnh",)}
            has_rel = bool(self.pending) and any(
                k in msg.slots for pk in self.pending.items for k in rel_keys.get(pk, ()))
            looks_readback = (
                msg.intent in ("readback", "wilco", "unknown")
                or "wilco" in msg.intents
                or (has_rel and not str(msg.intent).startswith("request_"))
            )
            tuned_during_readback = bool(
                self.auto_tune_com1 and self.pending and self.handoff_to and unit is not None
                and looks_readback and self.same_unit(unit, self.handoff_to)
                and not self.same_unit(self.pending.unit, unit)
            )
            readback_unit = self.pending.unit if tuned_during_readback else unit
            # Пилот вышел на связь с органом, куда его передали.
            # Пока он повторяет частоту после автонастройки, передачу не закрываем.
            if self.handoff_to and unit is not None and self.same_unit(unit, self.handoff_to) \
                    and not tuned_during_readback:
                self.controlling = unit
                self._set_handoff(None)
            elif self.controlling is None and unit.type != "atis":
                self.controlling = unit

            def _arrive_after_tune() -> None:
                if tuned_during_readback and self.pending is None and unit is not None:
                    self.controlling = unit
                    self._set_handoff(None)

            # Одно «добрый день» или «спасибо», пока ждём повтор, не считается ошибкой
            # и не открывает указание заново.
            if self.pending and self.same_unit(self.pending.unit, readback_unit) and self._pure_courtesy(msg, readback_unit):
                reply = self._courtesy_reply(msg, s, readback_unit)
                if reply:
                    out.append(reply)
                return out
            if self.pending and self.same_unit(self.pending.unit, readback_unit) and looks_readback:
                res = self._check_readback(msg, s)
                if res is not None:
                    _arrive_after_tune()
                    out.append(res)
                    return out
                # Голое «понял» закрыло указание без ответной реплики — не проваливаться в «повторите».
                # Верный readback частоты по-прежнему пропускается дальше (доклад на связи в той же фразе).
                if self.pending is None:
                    _arrive_after_tune()
                    return out
            # 2) направить к нужному органу
            if needed and self.strict_freq and not self.same_unit(unit, needed) and unit.type != needed.type:
                out.append(self.tx(unit, f"{{cs}}, {unit.callsign}, {self.handoff_template(needed)}", s))
                self._set_handoff(needed)
                return out
            handler = getattr(self, f"_h_{msg.intent}", None)
            if handler is None:
                handler = self._h_unknown
            res = handler(msg, s, unit)
            if res:
                out.append(res)
            return out
        finally:
            self._pilot_greet = False
            self._pilot_thanks = False
            self._pilot_goodbye = False

    # ------------------------------------------------------------------ readback
    def _lenient_readback(self) -> bool:
        mode = str(self.cfg["atc"].get("readback_strictness", "lenient")).strip().lower()
        return mode != "strict"

    def _bare_ack(self, msg: ParsedMessage, unit: Unit) -> bool:
        return is_bare_confirmation(
            msg.norm, callsign=self.r.cs_spoken, number=self.r.cs_number,
            extra=unit.callsign if unit else "")

    def _accept_pending(self, p: PendingReadback, s: SimState, *, valued: bool) -> Optional[Transmission]:
        unit = p.unit
        after, after_unit = p.after, p.after_unit
        only_freq = set(p.items) == {"freq"}
        self.pending = None
        parts = []
        if valued and self.cfg["atc"].get("confirm_correct_readback", True) and not only_freq:
            parts.append("правильно")
        if after:
            parts.append(after)
        if after_unit:
            self._set_handoff(after_unit)
        if not parts:
            return None
        return self.tx(unit, "{cs}, " + ", ".join(parts), s)

    def _check_readback(self, msg: ParsedMessage, s: SimState) -> Optional[Transmission]:
        p = self.pending
        sl = msg.slots
        wrong, missing = [], []
        for k, v in p.items.items():
            got = None
            if k == "level":
                got = sl.get("level") if sl.get("level") == v else sl.get("target_level", sl.get("level"))
            elif k == "alt_ft":
                got = sl.get("alt_ft") if sl.get("alt_ft") == v else sl.get("target_alt_ft", sl.get("alt_ft"))
            elif k == "squawk":
                got = sl.get("squawk")
                if got is None and str(v) in msg.norm.replace(" ", ""):
                    got = v
            elif k == "freq":
                got = sl.get("freq")
                if got is None:
                    a, b = f"{float(v):.3f}".rstrip("0").split(".")
                    if f"{a} {b}" in msg.norm or f"{a}.{b}" in msg.norm:
                        got = v
                if got is not None and abs(float(got) - float(v)) < 0.006:
                    got = v
            elif k == "runway":
                got = sl.get("runway")
                if got and len(got) == 2 and str(v)[:2] == got:
                    got = v      # сторону (левая/правая) не назвали — не придираемся
            elif k == "qnh":
                got = sl.get("qnh")
                if got is not None and abs(int(got) - int(v)) <= 1:
                    got = v
            if got is None:
                missing.append(k)
            elif str(got) != str(v):
                wrong.append(k)
        unit = p.unit
        if not wrong and not missing:
            return self._accept_pending(p, s, valued=True)
        # Голое подтверждение, даже если рядом позывной, «приём» или кривое имя органа
        # («шереметев делились … подтверждаю приём»). Неверное значение сюда не попадает.
        if not wrong and self._lenient_readback() and (msg.intent == "wilco" or self._bare_ack(msg, unit)):
            log.debug("readback закрыт подтверждением: %r", msg.norm)
            return self._accept_pending(p, s, valued=True)
        p.attempts += 1
        if p.attempts > 2:
            # Дважды попросили повторить — третий раз ту же фразу не крутим.
            log.debug("readback закрыт после повторных запросов: %r", msg.norm)
            return self._readback_ourselves(p, s)
        bad = wrong + missing
        word = "неправильно" if wrong else "подтвердите"
        items = ", ".join(self._item_tag(k, p.items[k]) for k in bad)
        tx = self.tx(unit, f"{{cs}}, {word}, {items}", s)
        return tx

    def _readback_ourselves(self, p: PendingReadback, s: SimState) -> Optional[Transmission]:
        """Сами называем значения и идём дальше (передача следующему органу)."""
        unit = p.unit
        after, after_unit = p.after, p.after_unit
        items = ", ".join(self._item_tag(k, v) for k, v in p.items.items())
        self.pending = None
        parts = [x for x in (items, after) if x]
        if after_unit:
            self._set_handoff(after_unit)
        if not parts:
            return None
        return self.tx(unit, "{cs}, " + ", ".join(parts), s)

    def _item_tag(self, k: str, v) -> str:
        return {"level": f"{{fl:{v}}}", "alt_ft": f"{{alt:{v}}}", "squawk": f"ответчик {{sq:{v}}}",
                "freq": f"частота {{freq:{v}}}", "runway": f"ВПП {{rwy:{v}}}",
                "qnh": f"{{qnh:{v}}}"}.get(k, str(v))

    # ------------------------------------------------------------------ вежливость
    _NO_COURTESY = (
        "неправильно", "подтвердите", "проверьте", "остановитесь", "не разреш",
        "не получено", "прекратите", "уходите на второй", "повторите", "не наблюдаю",
    )

    def _chance(self, name: str) -> bool:
        p = PROBS.get(self.chattiness, PROBS["normal"]).get(name, 0.0)
        if p <= 0:
            return False
        return self.talk.random() < p

    def _local_part(self, s: SimState) -> str:
        return day_part(hour_of(getattr(s, "local_time_sec", None))[0])

    def _pure_courtesy(self, msg: ParsedMessage, unit: Optional[Unit]) -> bool:
        """Только приветствие или прощание: позывной и орган можно, значения и мусор — нет."""
        if msg.slots or msg.intent in ("wilco", "readback") or "wilco" in msg.intents:
            return False
        if any(i not in ("check_in", "farewell", "unknown") for i in msg.intents):
            return False
        if not (msg.greet or msg.farewell):
            return False
        extra = unit.callsign if unit else ""
        return is_only_courtesy(msg.norm, self.r.cs_spoken, self.r.cs_number, extra)

    def _landing_farewell(self, template: str, s: SimState) -> bool:
        if "уход" in template or "второй" in template:
            return False
        if "посадку разрешаю" in template:
            return True
        nxt = self.handoff_to
        return bool(nxt and nxt.type == "tower" and not s.on_ground and "работайте с" in template)

    def _short_ack(self, template: str) -> bool:
        if any(tag in template for tag in ("{fl", "{fla", "{alt", "{sq", "{freq", "{rwy", "{qnh", "{wind")):
            return False
        if "работайте с" in template or "разреш" in template:
            return False
        return "понял" in template or "правильно" in template

    def _decorate(self, unit: Unit, template: str, s: SimState, kind: str) -> str:
        if self.emergency or kind != "atc" or self.chattiness == "off":
            return template
        if any(word in template for word in self._NO_COURTESY):
            return template
        part = self._local_part(s)
        key = unit.key
        first = key not in self._met
        self._met.add(key)
        greeting = ""
        if first and self._chance("greet"):
            greeting = self.talk.choice(greeting_options(part))
        elif not first and self._pilot_greet and self._chance("greet_back"):
            greeting = self.talk.choice(greeting_options(part))
        if greeting:
            template = insert_greeting(template, greeting)
        if "работайте с" in template or "посадку разрешаю" in template:
            if self._chance("farewell"):
                template = append_clause(
                    template, self.talk.choice(farewell_options(part, self._landing_farewell(template, s))))
        elif not greeting and self._short_ack(template) and self._chance("touch"):
            template = append_clause(template, "спасибо")
        return template

    def _courtesy_reply(self, msg: ParsedMessage, s: SimState, unit: Unit) -> Optional[Transmission]:
        """Короткий ответ на голое приветствие или прощание. Молчание — тоже ответ."""
        if self.chattiness == "off" or not self._chance("reply"):
            return None
        part = self._local_part(s)
        landing = (not s.on_ground) and (
            self.phase in (Phase.APPROACH, Phase.LANDING)
            or (unit.type == "tower" and self.phase in (Phase.DESCENT, Phase.APPROACH, Phase.LANDING)))
        phrase = self.talk.choice(reply_options(
            part, landing=landing and bool(msg.goodbye or msg.farewell),
            thanks=bool(msg.thanks) and not msg.goodbye, greet=bool(msg.greet) and not msg.farewell))
        return self.tx(unit, f"{{cs}}, {phrase}", s, decorate=False)

    # ------------------------------------------------------------------ обработчики намерений
    def _h_unknown(self, msg, s, unit):
        return self.tx(unit, "{cs}, повторите", s)

    def _h_farewell(self, msg, s, unit):
        return self._courtesy_reply(msg, s, unit)

    def _h_say_again(self, msg, s, unit):
        if self.last_tx:
            t = Transmission(self.last_tx.unit, self.last_tx.display, self.last_tx.speech, s.t)
            return t
        return None

    def _h_radio_check(self, msg, s, unit):
        return self.tx(unit, f"{{cs}}, {unit.callsign}, слышу вас отлично", s)

    def _h_request_atis(self, msg, s, unit):
        ap = self._airport_on_atis(s) or self._atis_context(unit)
        return self._play_atis(ap, s, force=True)

    def _weather_airport(self, msg: ParsedMessage, _s: SimState) -> Optional[Airport]:
        import re
        norm = msg.norm
        if re.search(r"назначен|прилет", norm):
            return self.arr
        if re.search(r"вылет\w*|отправлен", norm):
            return self.dep
        found = None
        for ap in self.airspace.airports.values():
            for name in (ap.name, ap.name_gen):
                token = (name or "").lower().replace("ё", "е")
                if len(token) >= 4 and re.search(rf"\b{re.escape(token)}\b", norm):
                    found = ap
            if re.search(rf"\b{ap.icao.lower()}\b", norm):
                found = ap
        return found or self._atis_context(None)

    def _h_request_weather(self, msg, s, unit):
        ap = self._weather_airport(msg, s)
        if ap is None:
            return self.tx(unit, "{cs}, погоду этого аэродрома не вижу", s, decorate=False)
        wx = self._weather_at(ap, s)
        if not wx.usable():
            return self.tx(unit, f"{{cs}}, фактической погоды {ap.name} нет", s, decorate=False)
        note = ""
        if wx.source == "sim" and ap.distance_km(s.lat, s.lon) > 30:
            note = "Сводки аэродрома нет, это погода у самолёта"
        disp, speech = render_broadcast(
            ap, wx, "", self._runway_for_atis(ap, s), remarks=note, mode="weather")
        cs_d, cs_s = self.r.render("{cs}")
        who = unit.callsign
        t = Transmission(unit, f"{cs_d}, {who}, {disp}", f"{cs_s}, {who}, {speech}", s.t, "atc")
        self.last_tx = t
        self.events_log.append(t)
        return t

    def _emergency_unit(self, s: SimState) -> Optional[Unit]:
        if self.controlling and self.controlling.type != "atis":
            return self.controlling
        sec = self.sector_unit(s)
        if sec:
            return sec
        for kind in ("tower", "approach", "radar", "delivery", "ground"):
            unit = self.dep.unit(kind)
            if unit:
                return unit
        return None

    def _emergency_report(self, msg: ParsedMessage) -> bool:
        import re
        if msg.intent not in ("unknown", "check_in", "readback", "wilco"):
            return False
        return bool(re.search(r"на борту|человек|топлив|душ", msg.norm))

    def _nearest_field(self, s: SimState) -> Tuple[Airport, str, int, int]:
        ap, dist = self.airspace.nearest_airport(s.lat, s.lon)
        if ap is None:
            ap, dist = self.dep, self.dep.distance_km(s.lat, s.lon)
        runway = ""
        if ap.runways:
            try:
                runway = ap.select_runway(s.wind_dir, s.wind_kt, arrival=True).id
            except Exception:
                runway = ap.runways[0].id
        hdg = int(round(bearing_deg(s.lat, s.lon, ap.lat, ap.lon))) % 360 or 360
        return ap, runway, max(0, int(round(dist))), hdg

    def _emergency_place(self, s: SimState) -> str:
        _ap, runway, km, hdg = self._nearest_field(s)
        rwy = f" ВПП {{rwy:{runway}}}," if runway else ""
        return f"Ближайший подходящий {_ap.name},{rwy} удаление {{km:{km}}}, курс {{hdg:{hdg}}}."

    def _mayday_text(self, s: SimState, from_squawk: bool) -> str:
        seen = "наблюдаю бедствие, ответчик {sq:7700}. " if from_squawk else "бедствие принял, приоритет ваш. "
        return ("{cs}, " + seen + "Доложите намерения, количество людей на борту и остаток топлива. "
                + self._emergency_place(s) + " По готовности ответчик {sq:7700}.")

    def _pan_text(self, s: SimState) -> str:
        return ("{cs}, срочность принял, приоритет ниже бедствия. "
                "Доложите намерения, количество людей на борту и остаток топлива. "
                + self._emergency_place(s) + " При необходимости ответчик {sq:7700}.")

    def _radio_fail_text(self, s: SimState) -> str:
        return ("{cs}, отказ радиосвязи, ответчик {sq:7600}. Если слышите, продолжайте по последнему разрешению. "
                + self._emergency_place(s))

    def _handle_emergency(self, msg: ParsedMessage, s: SimState, unit: Unit) -> Optional[Transmission]:
        if msg.intent == "emergency_cancel":
            return self._cancel_emergency(s, unit)
        if msg.intent == "emergency_pan":
            self.emergency, self.emergency_source = "pan", "voice"
            self.pending = None
            return self.tx(unit, self._pan_text(s), s, decorate=False)
        if msg.intent == "emergency_mayday":
            self.emergency, self.emergency_source = "mayday", "voice"
            self.pending = None
            return self.tx(unit, self._mayday_text(s, from_squawk=False), s, decorate=False)
        return self.tx(unit, "{cs}, понял, приоритет сохранён. Доложите намерения.", s, decorate=False)

    def _cancel_emergency(self, s: SimState, unit: Unit) -> Transmission:
        kind = self.emergency
        self.emergency = None
        self.emergency_source = ""
        if not kind:
            return self.tx(unit, "{cs}, бедствие не объявлялось", s, decorate=False)
        name = {"mayday": "бедствие", "pan": "срочность", "radio": "отказ радиосвязи"}.get(kind, "бедствие")
        tail = ""
        if f"{s.xpdr_code:04d}" in ("7700", "7600") and self.squawk:
            tail = f" Снимите код бедствия, установите ответчик {{sq:{self.squawk}}}."
        return self.tx(unit, f"{{cs}}, {name} отменено.{tail} Доложите намерения.", s, decorate=False)

    def _squawk_emergency(self, s: SimState, ctrl: Optional[Unit], speak_ok: bool) -> List[Event]:
        code = f"{s.xpdr_code:04d}"
        out: List[Event] = []
        if code == "7700" and self.emergency != "mayday":
            self.emergency, self.emergency_source = "mayday", "squawk"
            self.pending = None
            if speak_ok and ctrl is not None:
                out.append(self.tx(ctrl, self._mayday_text(s, from_squawk=True), s, decorate=False))
            else:
                hinted = self.hint("mayday", "Ответчик 7700 — бедствие", s, cooldown=30)
                if hinted:
                    out.append(hinted)
        elif code == "7600" and self.emergency not in ("radio", "mayday"):
            self.emergency, self.emergency_source = "radio", "squawk"
            self.pending = None
            if speak_ok and ctrl is not None:
                out.append(self.tx(ctrl, self._radio_fail_text(s), s, decorate=False))
            else:
                hinted = self.hint("radio_fail", "Ответчик 7600 — отказ радиосвязи", s, cooldown=30)
                if hinted:
                    out.append(hinted)
        elif self.emergency_source == "squawk" and code not in ("7700", "7600"):
            self.emergency = None
            self.emergency_source = ""
            hinted = self.hint("emergency_clear", "Код бедствия снят", s, cooldown=5)
            if hinted:
                out.append(hinted)
        return out

    def _h_atis_ack(self, msg, s, unit):
        ap = self._airport_on_atis(s) or self._atis_context(unit)
        got = self._atis_letter(s, ap) if ap else None
        if got and self.atis_ack.get(ap.icao) == got[0][0]:
            return self.tx(unit, f"{{cs}}, информация {got[0][1]} принята", s, decorate=False)
        if self._atis_mismatch:
            text = self._atis_mismatch
            self._atis_mismatch = ""
            return self.tx(unit, "{cs}, " + text, s, decorate=False)
        return self.tx(unit, "{cs}, назовите букву информации", s, decorate=False)

    def _h_wilco(self, msg, s, unit):
        if unit.type != "atis":
            return None
        ap = self.airspace.airports.get(unit.airport or "")
        got = self._atis_letter(s, ap) if ap else None
        if not got:
            return self.tx(unit, "{cs}, назовите букву информации", s, decorate=False)
        index, word = got[0]
        self.atis_ack[ap.icao] = index
        return self.tx(unit, f"{{cs}}, информация {word} принята", s, decorate=False)

    def _h_readback(self, msg, s, unit):
        # повторение без ожидающего readback — например, доклад частоты при переходе
        if any(k in msg.slots for k in ("level", "alt_ft")) and unit.type in ("control", "radar", "approach"):
            return self._h_check_in(msg, s, unit)
        return None

    def _clearance_text(self, s: SimState) -> Tuple[str, Dict]:
        if not self.dep_rwy:
            self.dep_rwy = self.dep.select_runway(s.wind_dir, s.wind_kt, False, self._forced_dep_rwy())
        if not self.squawk:
            self.squawk = self.dep.assign_squawk(self.rng)
        ic = self.initial_clearance()
        self.set_cleared(ic)
        sid, trans = self.sid()
        route = self.cfg["flight_plan"].get("route") or ""
        if self.plan and self.plan.origin == self.dep.icao:
            route = "по плану"       # маршрут уже в FMC, перечислять точки в эфире не нужно
        sid_txt = f"выход по схеме {self._proc_tag(sid)}" if sid else "выход по схеме согласно плану"
        if sid and trans and trans != sid:
            sid_txt += f" с переходом {{fix:{trans}}}"
        route_txt = f" по маршруту {route}" if route and route != "по плану" else " по плану"
        clr = "набор " + ("{fl:%d}" % ic.value if ic.kind == "fl" else "{alt:%d}" % ic.value)
        tpl = (f"{{cs}}, {self.unit_of(self.dep, 'delivery').callsign}, разрешено до {self.arr.name_gen}{route_txt}, "
               f"взлёт ВПП {{rwy:{self.dep_rwy.id}}}, {sid_txt}, {clr}, ответчик {{sq:{self.squawk}}}")
        items = {"squawk": self.squawk}
        items.update(self.clr_items(ic))
        return tpl, items

    def _h_request_clearance(self, msg, s, unit):
        tpl, items = self._clearance_text(s)
        self.flags["clearance"] = True
        ground = self.unit_of(self.dep, "ground")
        after, after_unit = None, None
        if not self.same_unit(ground, unit):
            after = f"по готовности к буксировке и запуску {self.handoff_template(ground)}"
            after_unit = ground
        return self.tx(unit, tpl, s, readback=items, after=after, after_unit=after_unit)

    def _need_clearance(self, s, unit):
        if self.flags["clearance"]:
            return None
        d = self.unit_of(self.dep, "delivery")
        if self.same_unit(d, unit):
            return None
        return self.tx(unit, f"{{cs}}, разрешение на вылет не получено, {self.handoff_template(d)}", s)

    def _h_request_push_start(self, msg, s, unit):
        r = self._need_clearance(s, unit)
        if r:
            return r
        self.flags["pushback"] = self.flags["startup"] = True
        self.tracker.pushback_cleared = True
        return self.tx(unit, f"{{cs}}, {unit.callsign}, буксировку и запуск разрешаю, {{qnh:{self.qnh(s)}}}", s)

    def _h_request_pushback(self, msg, s, unit):
        r = self._need_clearance(s, unit)
        if r:
            return r
        self.flags["pushback"] = True
        self.tracker.pushback_cleared = True
        return self.tx(unit, f"{{cs}}, {unit.callsign}, буксировку разрешаю", s)

    def _h_request_startup(self, msg, s, unit):
        r = self._need_clearance(s, unit)
        if r:
            return r
        self.flags["startup"] = True
        return self.tx(unit, f"{{cs}}, запуск разрешаю, {{qnh:{self.qnh(s)}}}", s)

    def _h_request_taxi(self, msg, s, unit):
        if self.phase in GROUND_ARR_PHASES:
            return self._h_request_taxi_in(msg, s, unit)
        r = self._need_clearance(s, unit)
        if r:
            return r
        if not self.dep_rwy:
            self.dep_rwy = self.dep.select_runway(s.wind_dir, s.wind_kt)
        self.flags["taxi"] = True
        tower = self.unit_of(self.dep, "tower")
        tpl = (f"{{cs}}, рулите к предварительному старту ВПП {{rwy:{self.dep_rwy.id}}}, "
               f"{{qnh:{self.qnh(s)}}}")
        if not self.same_unit(tower, unit):
            tpl += f", на предварительном {self.handoff_template(tower)}"
            self._set_handoff(tower)
        return self.tx(unit, tpl, s, readback={"runway": self.dep_rwy.id, "qnh": self.qnh(s)})

    def _h_request_lineup(self, msg, s, unit):
        if not self.dep_rwy:
            self.dep_rwy = self.dep.select_runway(s.wind_dir, s.wind_kt)
        wait = self._sequence_hold(s, unit, "lineup")
        if wait is not None:
            return wait
        self.flags["lineup"] = True
        self.tracker.lineup_cleared = True
        self._seq_want = ""
        if self.sequencer is not None:
            self.sequencer.reserve("player")
        return self.tx(unit, f"{{cs}}, {unit.callsign}, занимайте исполнительный старт ВПП {{rwy:{self.dep_rwy.id}}}", s,
                       readback={"runway": self.dep_rwy.id})

    def _h_ready_departure(self, msg, s, unit):
        if not self.dep_rwy:
            self.dep_rwy = self.dep.select_runway(s.wind_dir, s.wind_kt)
        if not self.flags["clearance"]:
            tpl, _ = self._clearance_text(s)
            self.flags["clearance"] = True
        wait = self._sequence_hold(s, unit, "takeoff")
        if wait is not None:
            return wait
        self.flags["lineup"] = self.flags["takeoff"] = True
        self.tracker.lineup_cleared = True
        self._seq_want = ""
        if self.sequencer is not None:
            self.sequencer.reserve("player")
        return self.tx(unit, f"{{cs}}, {unit.callsign}, ВПП {{rwy:{self.dep_rwy.id}}}, {self.wind_tag(s)}, взлёт разрешаю", s,
                       readback={"runway": self.dep_rwy.id})

    def _h_report_airborne(self, msg, s, unit):
        return self._h_check_in(msg, s, unit)

    def _h_check_in(self, msg, s, unit):
        ph = self.phase
        if unit.type == "atis":
            return self._play_atis(self._atis_context(unit), s, force=True)
        self.controlling = unit
        if unit.type in ("delivery",) and not self.flags["clearance"]:
            return self._h_request_clearance(msg, s, unit)
        if unit.type == "ground" and ph in GROUND_ARR_PHASES:
            return self._h_request_taxi_in(msg, s, unit)
        if unit.type == "ground" and ph in GROUND_DEP_PHASES:
            if not self.flags["clearance"]:
                return self._need_clearance(s, unit) or self.tx(unit, f"{{cs}}, {unit.callsign}, ожидайте", s)
            return self.tx(unit, f"{{cs}}, {unit.callsign}, доложите готовность к буксировке и запуску", s)
        if unit.type == "tower" and ph in (Phase.DESCENT, Phase.APPROACH):
            return self._h_request_landing(msg, s, unit)
        if unit.type == "tower" and ph in GROUND_DEP_PHASES:
            return self.tx(unit, f"{{cs}}, {unit.callsign}, доложите готовность к взлёту", s)
        if s.on_ground:
            return self.tx(unit, f"{{cs}}, {unit.callsign}, понял", s)
        # --- в воздухе: радар/подход/РЦ ---
        if unit.type == "control":
            if self.phase in (Phase.DESCENT, Phase.APPROACH) or self.flags["descent"]:
                c = self.cleared or Clearance("fl", self.terminal_fl(self.arr))
                return self.tx(unit, f"{{cs}}, {unit.callsign}, наблюдаю, {self.clr_tag(c, 'продолжайте снижение до' if c.kind=='alt' else 'снижайтесь')}", s,
                               readback=self.clr_items(c))
            if self.cleared and self.cleared.kind == "fl" and self.cleared.value >= self.cruise_fl:
                return self.tx(unit, f"{{cs}}, {unit.callsign}, наблюдаю, сохраняйте {{fl:{self.cleared.value}}}", s)
            c = Clearance("fl", self.cruise_fl)
            self.set_cleared(c)
            return self.tx(unit, f"{{cs}}, {unit.callsign}, наблюдаю, набирайте {{fl:{c.value}}}", s,
                           readback={"level": c.value})
        # radar/approach
        if ph in (Phase.TAKEOFF, Phase.CLIMB) and not self.flags["descent"]:
            c = Clearance("fl", self.terminal_fl(self.dep))
            self.set_cleared(c)
            return self.tx(unit, f"{{cs}}, {unit.callsign}, наблюдаю, набирайте {{fl:{c.value}}}", s,
                           readback={"level": c.value})
        # прибытие
        return self._arrival_terminal_checkin(s, unit)

    def _arrival_terminal_checkin(self, s, unit):
        if not self.arr_rwy:
            self.arr_rwy = self.arr.select_runway(s.wind_dir, s.wind_kt, True, self._forced_arr_rwy())
        units = self.arr_terminal_units()
        last_terminal = (not units) or self.same_unit(unit, units[-1])
        d = self.arr.distance_km(s.lat, s.lon)
        if last_terminal and d < self.arr.radar_radius_km + 10:
            return self._approach_clearance(s, unit, greet=True)
        alt = min(self.arr.transition_altitude_ft,
                  int(math.ceil((self.arr.elevation_ft + 4000) / 500.0) * 500))
        c = Clearance("alt", alt)
        self.set_cleared(c)
        self.flags["arr_approach_init"] = True
        star = self.star()
        star_txt = f"прибытие по схеме {self._proc_tag(star)}, " if star else ""
        return self.tx(unit, f"{{cs}}, {unit.callsign}, наблюдаю, снижайтесь до высоты {{alt:{alt}}}, "
                             f"{{qnh:{self.qnh(s)}}}, {star_txt}ожидайте заход {self.approach_kind()} ВПП {{rwy:{self.arr_rwy.id}}}", s,
                       readback={"alt_ft": alt, "qnh": self.qnh(s)})

    def _approach_clearance(self, s, unit, greet=False):
        if not self.arr_rwy:
            self.arr_rwy = self.arr.select_runway(s.wind_dir, s.wind_kt, True, self._forced_arr_rwy())
        alt = int(math.ceil((self.arr.elevation_ft + 2000) / 100.0) * 100)
        c = Clearance("alt", alt)
        self.set_cleared(c)
        self.flags["approach"] = True
        self.flags["arr_approach_init"] = True
        g = f"{unit.callsign}, наблюдаю, " if greet else ""
        appr = self.approach_kind()
        appr = appr if appr == "ILS" else f"по {appr}"
        return self.tx(unit, f"{{cs}}, {g}снижайтесь до высоты {{alt:{alt}}}, {{qnh:{self.qnh(s)}}}, "
                             f"заход {appr} ВПП {{rwy:{self.arr_rwy.id}}} разрешаю, доложите на посадочном", s,
                       readback={"alt_ft": alt, "qnh": self.qnh(s), "runway": self.arr_rwy.id})

    def _h_report_level(self, msg, s, unit):
        lvl = msg.slots.get("level")
        alt = msg.slots.get("alt_ft")
        if unit.type == "control" and not self.same_unit(unit, self.controlling):
            return self._h_check_in(msg, s, unit)
        if self.cleared and ((lvl and self.cleared.kind == "fl" and lvl != self.cleared.value) or
                             (alt and self.cleared.kind == "alt" and alt != self.cleared.value)):
            return self.tx(unit, f"{{cs}}, проверьте, вам разрешено {self._item_tag(self.clr_items(self.cleared).popitem()[0], self.cleared.value)}", s)
        return self.tx(unit, "{cs}, понял", s)

    def _h_request_climb(self, msg, s, unit):
        lvl = msg.slots.get("level") or msg.slots.get("target_level") or self.cruise_fl
        c = Clearance("fl", int(lvl))
        self.set_cleared(c)
        return self.tx(unit, f"{{cs}}, набирайте {{fl:{c.value}}}", s, readback={"level": c.value})

    def tod_km(self, s: SimState) -> float:
        above = max(0.0, s.alt_ind_ft - self.arr.elevation_ft)
        return above / 1000.0 * 3.0 * 1.852 + 20.0

    def _h_request_descent(self, msg, s, unit):
        d = self.dist_to_go_km(s)
        if unit.type == "control":
            if d > self.tod_km(s) + 60:
                return self.tx(unit, f"{{cs}}, ожидайте снижение через {{km:{int((d - self.tod_km(s)) // 10 * 10)}}}", s)
            return self._issue_descent(s, unit)
        return self._arrival_terminal_checkin(s, unit)

    def _issue_descent(self, s, unit):
        c = Clearance("fl", self.terminal_fl(self.arr))
        self.set_cleared(c)
        self.flags["descent"] = True
        star = self.star()
        star_txt = f", ожидайте прибытие по схеме {self._proc_tag(star)}" if star else ""
        return self.tx(unit, f"{{cs}}, снижайтесь до {{fla:{c.value}}}{star_txt}", s, readback={"level": c.value})

    def _h_request_approach(self, msg, s, unit):
        if unit.type == "control":
            return self._h_request_descent(msg, s, unit)
        return self._approach_clearance(s, unit)

    def _h_report_established(self, msg, s, unit):
        tower = self.unit_of(self.arr, "tower")
        if not self.same_unit(tower, unit):
            self.flags["tower_handoff_arr"] = True
            self._set_handoff(tower)
            return self.tx(unit, f"{{cs}}, {self.handoff_template(tower)}", s, readback={"freq": tower.freq})
        return self._h_request_landing(msg, s, unit)

    def _h_request_landing(self, msg, s, unit):
        if not self.arr_rwy:
            self.arr_rwy = self.arr.select_runway(s.wind_dir, s.wind_kt, True)
        self.controlling = unit
        wait = self._sequence_hold(s, unit, "landing")
        if wait is not None:
            return wait
        self.flags["landing"] = True
        self._seq_want = ""
        if self.sequencer is not None:
            self.sequencer.reserve("player")
        return self.tx(unit, f"{{cs}}, {unit.callsign}, {self.wind_tag(s)}, ВПП {{rwy:{self.arr_rwy.id}}}, посадку разрешаю", s,
                       readback={"runway": self.arr_rwy.id})

    def _h_going_around(self, msg, s, unit):
        self.flags["landing"] = self.flags["approach"] = self.flags["tower_handoff_arr"] = False
        self._seq_want = ""
        self._seq_vacate_said = False
        if self.sequencer is not None:
            self.sequencer.leave_queue("player")
        alt = int(math.ceil((self.arr.elevation_ft + 3000) / 500.0) * 500)
        alt = min(alt, self.arr.transition_altitude_ft)
        self.set_cleared(Clearance("alt", alt))
        nxt = (self.arr_terminal_units() or [self.sector_unit(s) or unit])[-1]
        tpl = f"{{cs}}, понял, по схеме ухода набирайте {{alt:{alt}}}"
        if not self.same_unit(nxt, unit):
            tpl += f", {self.handoff_template(nxt)}"
            self._set_handoff(nxt)
        return self.tx(unit, tpl, s, readback={"alt_ft": alt})

    def _h_runway_vacated(self, msg, s, unit):
        ground = self.unit_of(self.arr, "ground")
        if self.same_unit(ground, unit):
            return self._h_request_taxi_in(msg, s, unit)
        self.flags["ground_handoff_arr"] = True
        self._set_handoff(ground)
        return self.tx(unit, f"{{cs}}, {self.handoff_template(ground)}", s, readback={"freq": ground.freq})

    def _h_request_taxi_in(self, msg, s, unit):
        stand = self.cfg["flight_plan"].get("arrival_stand") or msg.slots.get("stand") or ""
        self.flags["taxi_in"] = True
        where = f"на стоянку {stand}" if stand else "на стоянку по указанию сигнальщика"
        return self.tx(unit, f"{{cs}}, {unit.callsign}, рулите {where}", s)

    # ------------------------------------------------------------------ проактивные передачи
    def _can_speak(self, s: SimState, gap: float = 8.0) -> bool:
        if self.pending and s.t - self.pending.t < 10:
            return False
        return s.t - self.last_proactive_t >= gap

    def _pro(self, unit: Unit, tpl: str, s: SimState, **kw) -> Transmission:
        self.last_proactive_t = s.t
        return self.tx(unit, tpl, s, **kw)

    def _on_freq(self, s: SimState, unit: Optional[Unit]) -> bool:
        if unit is None:
            return False
        return (not self.strict_freq) or unit.matches_khz(s.com1_khz)

    def _route_points(self, s: SimState) -> Tuple[List[Tuple[float, float]], List[str]]:
        points = [(s.lat, s.lon), (self.dep.lat, self.dep.lon), (self.arr.lat, self.arr.lon)]
        icaos = [self.dep.icao, self.arr.icao]
        raw = (self.cfg.get("flight_plan") or {}).get("alternates") or []
        if isinstance(raw, str):
            raw = [raw]
        for icao in raw:
            code = str(icao).strip().upper()
            if not code:
                continue
            icaos.append(code)
            ap = self.airspace.airports.get(code)
            if ap:
                points.append((ap.lat, ap.lon))
        if self.plan:
            icaos.extend([self.plan.origin, self.plan.dest])
            points.extend((w.lat, w.lon) for w in self.plan.waypoints if w.has_pos)
        return points, icaos

    def _refresh_nearby(self, s: SimState) -> None:
        nav = getattr(self, "nav", None)
        if nav is None:
            return
        key = None
        if self.plan:
            key = (self.plan.origin, self.plan.dest, tuple(w.ident for w in self.plan.waypoints))
        if self._nav_key == key and s.t - self._nav_t < 60:
            return
        points, icaos = self._route_points(s)
        try:
            self.nearby = nav.corridor(points, float(self.nav_radius_km or 50), icaos)
        except Exception:
            log.exception("коридор навигации")
            return
        self._nav_t = s.t
        self._nav_key = key

    def _proactive(self, s: SimState) -> List[Optional[Event]]:
        out: List[Optional[Event]] = []
        self._refresh_nearby(s)
        ph = self.phase
        ctrl = self.controlling
        # напоминание о readback
        if self.pending and not self.pending.reminded and \
                s.t - self.pending.t > float(self.cfg["atc"].get("readback_timeout_s", 20)):
            self.pending.reminded = True
            if self._on_freq(s, self.pending.unit):
                out.append(self.tx(self.pending.unit, "{cs}, подтвердите приём", s))
            else:
                self.pending = None
        if not self._can_speak(s) or ctrl is None:
            return out
        if not self._on_freq(s, ctrl):
            return out    # пилот не на частоте текущего органа — говорить бесполезно

        # Вышка -> радар/подход/РЦ после взлёта
        if ph == Phase.CLIMB and ctrl.type == "tower" and not self.flags["dep_handoff"] and s.agl_ft > 1000:
            nxt = self.dep_terminal_unit() or self.sector_unit(s)
            if nxt and not self.same_unit(nxt, ctrl):
                self.flags["dep_handoff"] = True
                self._set_handoff(nxt)
                out.append(self._pro(ctrl, f"{{cs}}, {self.handoff_template(nxt)}", s, readback={"freq": nxt.freq}))
                return out
        # Радар/подход вылета -> РЦ
        if ctrl.type in ("radar", "approach") and ctrl.airport == self.dep.icao and ph in (Phase.CLIMB, Phase.CRUISE) \
                and not self.flags["acc_handoff"]:
            if s.alt_ind_ft > self.terminal_fl(self.dep) * 100 - 2500 or \
                    self.dep.distance_km(s.lat, s.lon) > self.dep.approach_radius_km:
                nxt = self.sector_unit(s)
                if nxt:
                    self.flags["acc_handoff"] = True
                    self._set_handoff(nxt)
                    out.append(self._pro(ctrl, f"{{cs}}, {self.handoff_template(nxt)}", s, readback={"freq": nxt.freq}))
                    return out
        if ctrl.type == "control" and not s.on_ground:
            d_arr = self.arr.distance_km(s.lat, s.lon)
            # смена сектора РЦ (Москва -> Санкт-Петербург и т.п.)
            sec = self.airspace.sector_at(s.lat, s.lon, s.alt_msl_ft)
            if sec and sec.id != ctrl.sector_id and abs(sec.unit().khz - ctrl.khz) > 3:
                nxt = sec.unit()
                if not self.same_unit(self.handoff_to, nxt):
                    self._set_handoff(nxt)
                    out.append(self._pro(ctrl, f"{{cs}}, {self.handoff_template(nxt)}", s, readback={"freq": nxt.freq}))
                    return out
            # снижение
            if self.cfg["atc"].get("auto_descent", True) and not self.flags["descent"] and \
                    ph in (Phase.CRUISE, Phase.CLIMB, Phase.DESCENT) and self.dist_to_go_km(s) <= self.tod_km(s):
                out.append(self._issue_descent(s, ctrl))
                self.last_proactive_t = s.t
                return out
            # передача на подход прибытия
            terms = self.arr_terminal_units()
            if self.flags["descent"] and d_arr < self.arr.approach_radius_km:
                nxt = terms[0] if terms else self.arr.unit("tower")
                if nxt and not self.same_unit(self.handoff_to, nxt):
                    self._set_handoff(nxt)
                    out.append(self._pro(ctrl, f"{{cs}}, {self.handoff_template(nxt)}", s, readback={"freq": nxt.freq}))
                    return out
                if nxt is None and not self.flags["approach"] and d_arr < 40:
                    out.append(self._approach_clearance(s, ctrl))
                    self.last_proactive_t = s.t
                    return out
        # Подход -> Круг (если на аэродроме оба)
        terms = self.arr_terminal_units()
        if ctrl.airport == self.arr.icao and ctrl.type in ("approach", "radar") and not s.on_ground:
            d_arr = self.arr.distance_km(s.lat, s.lon)
            if len(terms) == 2 and self.same_unit(ctrl, terms[0]) and d_arr < self.arr.radar_radius_km:
                nxt = terms[1]
                if not self.same_unit(self.handoff_to, nxt):
                    self._set_handoff(nxt)
                    out.append(self._pro(ctrl, f"{{cs}}, {self.handoff_template(nxt)}", s, readback={"freq": nxt.freq}))
                    return out
            last = self.same_unit(ctrl, terms[-1]) if terms else False
            if last and not self.flags["approach"] and d_arr < self.arr.radar_radius_km:
                out.append(self._approach_clearance(s, ctrl))
                self.last_proactive_t = s.t
                return out
            # автоматическое обнаружение выхода на посадочный курс
            if self.flags["approach"] and self.arr_rwy and not self.flags["tower_handoff_arr"]:
                aligned = angle_diff(s.hdg_mag, self.arr_rwy.hdg) < 15
                if aligned and d_arr < 22 and (s.alt_ind_ft - self.arr.elevation_ft) < 4000:
                    if self._held("estab", True, s.t, 20):
                        tower = self.arr.unit("tower")
                        if tower:
                            self.flags["tower_handoff_arr"] = True
                            self._set_handoff(tower)
                            out.append(self._pro(ctrl, f"{{cs}}, {self.handoff_template(tower)}", s,
                                                 readback={"freq": tower.freq}))
                            return out
                else:
                    self._held("estab", False, s.t, 0)
        sequenced = self._sequence_proactive(s, ctrl, ph)
        if sequenced:
            out.extend(sequenced)
            return out
        # Вышка -> Руление после посадки
        if ph in (Phase.TAXI_IN,) and ctrl.type == "tower" and not self.flags["ground_handoff_arr"]:
            if s.t - self.tracker.since > 5:
                ground = self.arr.unit("ground")
                if ground:
                    self.flags["ground_handoff_arr"] = True
                    self._set_handoff(ground)
                    out.append(self._pro(ctrl, f"{{cs}}, после освобождения ВПП {self.handoff_template(ground)}", s,
                                         readback={"freq": ground.freq}))
                    return out
        return out

    def _held(self, name: str, cond: bool, t: float, dur: float) -> bool:
        if not cond:
            self.timers.pop(name, None)
            return False
        st = self.timers.setdefault(name, t)
        return t - st >= dur

    # ------------------------------------------------------------------ мониторинг процедур
    def _monitor(self, s: SimState) -> List[Optional[Event]]:
        out: List[Optional[Event]] = []
        ph = self.phase
        voice = self.cfg["atc"].get("voice_warnings", True)
        ctrl = self.controlling
        speak_ok = voice and ctrl is not None and self._on_freq(s, ctrl)

        # --- огни ---
        if (
            ph in (Phase.PARKED, Phase.PUSHBACK, Phase.STARTUP, Phase.TAXI_OUT)
            and (s.engines_running or ph == Phase.PUSHBACK)
            and not s.beacon
        ):
            out.append(self.hint("beacon", "Проблесковый маяк (BEACON / ANTI-COLLISION) выключен при запуске/буксировке", s))
        if ph == Phase.TAKEOFF and not s.landing_lights:
            out.append(self.hint("ldg_to", "Посадочные фары выключены на взлёте", s))
        if ph in (Phase.TAKEOFF, Phase.LINEUP) and not s.strobe:
            out.append(self.hint("strobe", "Стробы (STROBE) выключены на ВПП", s))
        if ph == Phase.APPROACH and not s.landing_lights and s.agl_ft < 5000:
            out.append(self.hint("ldg_app", "Посадочные фары выключены на заходе", s))
        if ph == Phase.APPROACH and not s.gear_down and 0 < s.agl_ft < 1500:
            out.append(self.hint("gear", "ШАССИ НЕ ВЫПУЩЕНО ниже 1500 ft AGL!", s, cooldown=30))

        # --- ответчик ---
        out.extend(self._squawk_emergency(s, ctrl, speak_ok))
        airborne = not s.on_ground and ph in AIRBORNE_PHASES
        alt_rep = s.xpdr_alt_reporting
        if self._held("xpdr_mode", airborne and not alt_rep, s.t, 30):
            if speak_ok and self.cooldown_ok("xpdr_mode_v", s, 120):
                out.append(self.tx(ctrl, "{cs}, ответчик не наблюдаю, проверьте режим ответчика", s, kind="warning"))
            else:
                out.append(self.hint("xpdr_mode", "Ответчик не в режиме ALT/TA/RA", s))
        code_now = f"{s.xpdr_code:04d}"
        if self.squawk and self.pending is None and not self.emergency and code_now not in ("7700", "7600") \
                and (airborne or ph in (Phase.TAXI_OUT, Phase.LINEUP)):
            if self._held("xpdr_code", code_now != self.squawk, s.t, 25):
                if speak_ok and airborne and self.cooldown_ok("xpdr_code_v", s, 120):
                    out.append(self.tx(ctrl, f"{{cs}}, проверьте код ответчика, установите {{sq:{self.squawk}}}", s, kind="warning"))
                else:
                    out.append(self.hint("xpdr_code", f"Код ответчика {s.xpdr_code:04d}, назначен {self.squawk}", s))

        # --- движение без разрешений ---
        if ph == Phase.PUSHBACK and not self.flags["pushback"]:
            out.append(self.hint("push_noclr", "Буксировка без разрешения диспетчера", s))
        if ph == Phase.TAXI_OUT and not self.flags["taxi"] and self._held("taxi_noclr", s.gs_kt > 5, s.t, 5):
            if speak_ok and self.cooldown_ok("taxi_noclr_v", s, 120):
                out.append(self.tx(ctrl, "{cs}, остановитесь, руление не разрешено", s, kind="warning"))
            else:
                out.append(self.hint("taxi_noclr", "Руление без разрешения", s))
        if ph == Phase.TAKEOFF and not self.flags["takeoff"] and s.on_ground:
            tower = self.unit_of(self.dep, "tower")
            if s.gs_kt < 90 and voice and self._on_freq(s, tower) and self.cooldown_ok("to_noclr_v", s, 60):
                out.append(self.tx(tower, "{cs}, взлёт не разрешён, прекратите взлёт", s, kind="warning"))
            else:
                out.append(self.hint("to_noclr", "Взлёт без разрешения!", s))
        if ph == Phase.APPROACH and not self.flags["landing"] and 0 < s.agl_ft < 300 and not s.on_ground:
            if speak_ok and self.cooldown_ok("ldg_noclr_v", s, 60):
                out.append(self.tx(ctrl, "{cs}, посадка не разрешена, уходите на второй круг", s, kind="warning"))
            else:
                out.append(self.hint("ldg_noclr", "Нет разрешения на посадку!", s, cooldown=30))

        # --- высота ---
        if airborne and self.cleared and ph not in (Phase.TAKEOFF,) and not self.flags["approach"]:
            cur = pressure_alt(s) if self.cleared.kind == "fl" else qnh_alt(s)
            tgt = self.cleared.as_feet(s.qnh_hpa)
            dev = cur - tgt
            climbing_to = s.vs_fpm > 300 and dev > 300   # проскочили вверх
            descending_to = s.vs_fpm < -300 and dev < -300   # проскочили вниз
            level_off = abs(s.vs_fpm) < 300 and abs(dev) > 300
            started_above = getattr(self, "_clr_dir", None)
            if (climbing_to or descending_to) and self._held("alt_bust", True, s.t, 4):
                if speak_ok and self.cooldown_ok("alt_bust_v", s, 60):
                    tag = self._item_tag("level" if self.cleared.kind == "fl" else "alt_ft", self.cleared.value)
                    out.append(self.tx(ctrl, f"{{cs}}, проверьте высоту, вам разрешено {tag}", s, kind="warning"))
                else:
                    out.append(self.hint("alt_bust", f"Отклонение от разрешённой высоты: {dev:+.0f} ft", s, cooldown=45))
            elif not (climbing_to or descending_to):
                self._held("alt_bust", False, s.t, 0)
            if self._held("alt_lvl", level_off, s.t, 90):
                out.append(self.hint("alt_lvl", f"Горизонтальный полёт не на разрешённой высоте ({dev:+.0f} ft)", s))

        # --- давление: стандарт выше ЭП / QNH ниже ВП ---
        if airborne:
            ap = self.dep if ph in (Phase.CLIMB, Phase.TAKEOFF) else self.arr
            tl_ft = ap.transition_level(s.qnh_hpa) * 100
            ta_ft = ap.transition_altitude_ft
            std = abs(s.baro_set_hpa - 1013.25) < 0.7
            pa = pressure_alt(s)
            if self._held("baro_std", pa > tl_ft + 1000 and not std, s.t, 30):
                out.append(self.hint("baro_std", f"Выше эшелона перехода (FL{tl_ft // 100:03.0f}) — установите стандартное давление 1013", s))
            if self._held("baro_qnh", qnh_alt(s) < ta_ft - 1000 and std and abs(s.qnh_hpa - 1013.25) > 1.5 and s.vs_fpm < 0,
                          s.t, 30):
                out.append(self.hint("baro_qnh", f"Ниже высоты перехода ({ta_ft} ft) — установите QNH {self.qnh(s)}", s))

        # --- скорость ---
        lim = float(self.cfg["atc"].get("speed_limit_kt", 250) or 0)
        if lim and airborne and self._held("spd", qnh_alt(s) < 10000 and s.ias_kt > lim + 10, s.t, 15):
            out.append(self.hint("spd", f"Скорость {s.ias_kt:.0f} kt ниже 10000 ft (учебное ограничение {lim:.0f} kt)", s))
        return out

    # ------------------------------------------------------------------ очередь ВПП (игрок + AI)
    def attach_sequencer(self, sequencer) -> None:
        """Подключить общий секвенсер. ``None`` возвращает прежний цикл без очереди."""
        self.sequencer = sequencer

    def issue_traffic_hold(self, s: SimState, other: str):
        """Игрок стоит: уступить AI, который уже ждёт."""
        if self._traffic_hold_said and self._traffic_hold_for == other:
            return None
        if not getattr(s, "on_ground", True):
            return None
        unit = self.unit_of(self.dep if s.on_ground else self.arr, "ground", s)
        if unit is None:
            unit = self.controlling
        if unit is None:
            return None
        self._traffic_hold_for = other
        self._traffic_hold_said = True
        return self.tx(unit, f"{{cs}}, ожидайте на месте, пропустите {other}", s)

    def issue_traffic_continue(self, s: SimState):
        unit = self.unit_of(self.dep if s.on_ground else self.arr, "ground", s)
        if unit is None:
            unit = self.controlling
        if unit is None:
            return None
        self._traffic_hold_for = ""
        self._traffic_hold_said = False
        return self.tx(unit, "{cs}, продолжайте руление", s)

    def observe_traffic(self, pilots) -> None:
        """Снимки AI для общей очереди. Вышка AI может делать то же через тот же объект."""
        seq = self.sequencer
        if seq is None:
            return
        seen = {"player"}
        for pilot in pilots or ():
            seq.observe_pilot(pilot)
            ident = getattr(getattr(pilot, "plan", None), "ident", "")
            if ident:
                seen.add(str(ident))
        for craft in seq.snapshot():
            if craft.ident not in seen:
                seq.remove(craft.ident)

    def _player_runway(self, s: SimState) -> str:
        if self.phase in (Phase.DESCENT, Phase.APPROACH, Phase.LANDING, Phase.TAXI_IN, Phase.ARRIVED):
            if not self.arr_rwy:
                self.arr_rwy = self.arr.select_runway(s.wind_dir, s.wind_kt, True)
            return self.arr_rwy.id if self.arr_rwy else ""
        if not self.dep_rwy:
            self.dep_rwy = self.dep.select_runway(s.wind_dir, s.wind_kt)
        return self.dep_rwy.id if self.dep_rwy else ""

    def _player_role(self, s: Optional[SimState] = None) -> str:
        if self._seq_want == "landing" or self.flags.get("landing"):
            return "arrival"
        if self.phase in (Phase.DESCENT, Phase.APPROACH, Phase.LANDING, Phase.TAXI_IN, Phase.ARRIVED):
            return "arrival"
        if s is not None and not s.on_ground and self.arr.distance_km(s.lat, s.lon) < 30:
            return "arrival"
        if self.phase in (Phase.CLIMB, Phase.CRUISE) and self.flags.get("landing"):
            return "arrival"
        return "departure"

    def _observe_sequence(self, s: SimState) -> None:
        seq = self.sequencer
        if seq is None:
            return
        from .ai.sequence import player_stage_from_phase
        from .navdata.trajectory import regional_variation
        from .traffic.separation import TrafficContact, player_from_sim

        contact = player_from_sim(s)
        if contact is None:
            # Тесты контроллера часто ставят борт в центр поля без полной модели.
            if not s.connected:
                seq.remove("player")
                return
            heading = (float(s.hdg_mag) + regional_variation(s.lat, s.lon)) % 360.0
            contact = TrafficContact(
                ident="player", lat=float(s.lat), lon=float(s.lon),
                heading_deg=heading, gs_kt=float(s.gs_kt), on_ground=bool(s.on_ground),
                alt_ft=float(s.alt_msl_ft), is_player=True,
            )
        runway = self._player_runway(s)
        role = self._player_role(s)
        stage = player_stage_from_phase(self.phase, on_ground=bool(s.on_ground))
        requested = bool(self._seq_want) or (
            (role == "departure" and (self.flags["lineup"] or self.flags["takeoff"]) and s.on_ground)
            or (role == "arrival" and self.flags["landing"] and not s.on_ground)
        )
        seq.observe_player(
            contact,
            runway=runway,
            role=role,
            stage=stage,
            icao_type=self.player_icao_type,
            callsign=self.r.callsign,
            requested=requested,
        )
        if requested and role == "arrival":
            seq.join_arrival("player", runway=runway)
        elif requested:
            seq.join_departure("player", runway=runway)
        reserved = bool(
            (self.flags.get("landing") and not s.on_ground)
            or ((self.flags.get("lineup") or self.flags.get("takeoff")) and s.on_ground)
        )
        craft = seq.aircraft("player")
        occupying = bool(craft is not None and craft.occupying)
        if reserved:
            seq.reserve("player")
        elif not occupying:
            seq.release_reservation("player")

    def _sequence_allows(self, kind: str, s: SimState) -> bool:
        seq = self.sequencer
        if seq is None:
            return True
        self._observe_sequence(s)
        runway = self._player_runway(s)
        if kind == "lineup":
            return seq.may_lineup("player", runway)
        if kind == "takeoff":
            # «К взлёту готов» с предварительного по-прежнему открывает взлёт,
            # если игрок первый и полоса свободна.
            return seq.may_takeoff("player", runway) or seq.may_lineup("player", runway)
        if kind == "landing":
            return seq.may_land("player", runway)
        return True

    def _sequence_hold(self, s: SimState, unit, kind: str):
        seq = self.sequencer
        if seq is None:
            return None
        self._seq_want = kind
        runway = self._player_runway(s)
        if kind == "landing":
            seq.join_arrival("player", runway=runway)
        else:
            seq.join_departure("player", runway=runway)
        self._observe_sequence(s)
        if self._sequence_allows(kind, s):
            return None
        slot = seq.slot("player", runway)
        body = slot.wait_template() if slot is not None else "ожидайте"
        self._seq_hold_said = True
        return self.tx(unit, f"{{cs}}, {unit.callsign}, {body}", s)

    def _sequence_proactive(self, s: SimState, ctrl, ph) -> List[Transmission]:
        seq = self.sequencer
        if seq is None or ctrl is None or ctrl.type != "tower":
            return []
        out: List[Transmission] = []
        self._observe_sequence(s)
        runway = self._player_runway(s)
        # После посадки — освобождение по реальной РД, если она известна.
        if (
            (ph in (Phase.LANDING, Phase.TAXI_IN) or (self.flags["landing"] and s.on_ground))
            and s.on_ground
            and not self._seq_vacate_said
        ):
            slot = seq.slot("player", runway)
            template = slot.vacate_template() if slot is not None else "освобождайте ВПП"
            self._seq_vacate_said = True
            out.append(self._pro(ctrl, f"{{cs}}, {template}", s))
            return out
        want = self._seq_want
        if not want:
            return []
        if want == "lineup" and self.flags["lineup"]:
            self._seq_want = ""
            return []
        if want == "takeoff" and self.flags["takeoff"]:
            self._seq_want = ""
            return []
        if want == "landing" and self.flags["landing"]:
            self._seq_want = ""
            return []
        if not self._sequence_allows(want, s):
            return []
        if want == "lineup":
            if not self.dep_rwy:
                self.dep_rwy = self.dep.select_runway(s.wind_dir, s.wind_kt)
            self.flags["lineup"] = True
            self.tracker.lineup_cleared = True
            self._seq_want = ""
            seq.reserve("player")
            out.append(self._pro(
                ctrl,
                f"{{cs}}, {ctrl.callsign}, занимайте исполнительный старт ВПП {{rwy:{self.dep_rwy.id}}}",
                s, readback={"runway": self.dep_rwy.id},
            ))
            return out
        if want == "takeoff":
            if not self.dep_rwy:
                self.dep_rwy = self.dep.select_runway(s.wind_dir, s.wind_kt)
            self.flags["lineup"] = self.flags["takeoff"] = True
            self.tracker.lineup_cleared = True
            self._seq_want = ""
            seq.reserve("player")
            out.append(self._pro(
                ctrl,
                f"{{cs}}, {ctrl.callsign}, ВПП {{rwy:{self.dep_rwy.id}}}, {self.wind_tag(s)}, взлёт разрешаю",
                s, readback={"runway": self.dep_rwy.id},
            ))
            return out
        if want == "landing":
            if not self.arr_rwy:
                self.arr_rwy = self.arr.select_runway(s.wind_dir, s.wind_kt, True)
            self.flags["landing"] = True
            self._seq_want = ""
            seq.reserve("player")
            out.append(self._pro(
                ctrl,
                f"{{cs}}, {ctrl.callsign}, {self.wind_tag(s)}, ВПП {{rwy:{self.arr_rwy.id}}}, посадку разрешаю",
                s, readback={"runway": self.arr_rwy.id},
            ))
            return out
        return []

    # ------------------------------------------------------------------ сводка для UI
    def _atis_status(self) -> str:
        ap = self.dep if self.phase in GROUND_DEP_PHASES or self.phase in (Phase.TAKEOFF, Phase.CLIMB) else self.arr
        got = self._atis_letter(self.sim, ap)
        if not got:
            return "-"
        (index, word), _wx = got
        ack = "получена" if self.atis_ack.get(ap.icao) == index else "не подтверждена"
        return f"{ap.icao} {word}, {ack}"

    def status(self) -> Dict[str, str]:
        c = self.cleared
        clr = "-" if not c else (f"FL{c.value:03d}" if c.kind == "fl" else f"{c.value} ft QNH")
        return {
            "phase": self.phase.value,
            "controlling": f"{self.controlling.callsign} {self.controlling.freq:.3f}" if self.controlling else "-",
            "handoff": f"{self.handoff_to.callsign} {self.handoff_to.freq:.3f}" if self.handoff_to else "-",
            "cleared": clr,
            "squawk": self.squawk or "-",
            "dep_rwy": self.dep_rwy.id if self.dep_rwy else "-",
            "arr_rwy": self.arr_rwy.id if self.arr_rwy else "-",
            "pending": ", ".join(f"{k}={v}" for k, v in self.pending.items.items()) if self.pending else "-",
            "callsign": f"{self.r.callsign} ({self._callsign_origin()})",
            "atis": self._atis_status(),
            "emergency": {"mayday": "БЕДСТВИЕ", "pan": "СРОЧНОСТЬ", "radio": "ОТКАЗ РАДИО"}.get(self.emergency or "", ""),
            "route": f"{self.dep.icao} → {self.arr.icao}, FL{self.cruise_fl:03d}",
            "plan": self.plan.summary() if self.plan else "нет (config.yaml)",
            "ctrl_type": self.controlling.type if self.controlling else "",
            "nav": self.nearby.summary() if self.nearby is not None and self.nearby.summary() else "",
        }
