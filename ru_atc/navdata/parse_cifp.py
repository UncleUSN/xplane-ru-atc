"""Процедуры CIFP: записи ARINC 424, как в ``Resources/default data/CIFP/<ICAO>.dat``.

X-Plane кладёт в CIFP те же 132-символьные записи, что и FAA CIFP.
Нужны первичные записи процедур аэродрома (секция P, подсекции D/E/F):

* 14–19 идентификатор схемы, 20 тип участка, 21–25 переход, 27–29 номер,
  30–34 точка, 48–49 путь (TF, IF, …).
* Дальше по той же первичной записи: курс, радиус дуги, ограничения высоты
  и скорости, вертикальный угол, центр дуги RF. Колонки — ARINC 424-18,
  как у первичной записи SID/STAR/захода.

Продолжение (цифра 2–9 в колонке 39) в этих полях не несёт путь и пропускается.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Iterator, List, Optional

PATH_TERMS = {
    "IF", "TF", "CF", "DF", "FA", "FC", "FD", "FM", "CA", "CD", "CI", "CR",
    "AF", "VA", "VD", "VI", "VM", "VR", "PI", "HA", "HF", "HM", "RF",
}
KIND = {"D": "sid", "E": "star", "F": "approach"}
KIND_CODE = {"sid": "D", "star": "E", "approach": "F"}
_RUNWAY = re.compile(r"^(?:RW)?(\d{2}[LRC]?)$", re.I)
_RECORD_LEN = 132


@dataclass
class ProcedureLeg:
    airport: str
    kind: str
    ident: str
    route_type: str
    transition: str
    runway: str
    seq: int
    fix: str
    path_term: str
    fix_region: str = ""
    description: str = ""
    turn: str = ""
    recommended_navaid: str = ""
    arc_radius_nm: Optional[float] = None
    theta_deg: Optional[float] = None
    rho_nm: Optional[float] = None
    course_deg: Optional[float] = None
    course_true: bool = False
    distance_nm: Optional[float] = None
    distance_min: Optional[float] = None
    alt_desc: str = ""
    alt1_ft: Optional[float] = None
    alt2_ft: Optional[float] = None
    speed_kt: Optional[float] = None
    speed_desc: str = ""
    vertical_angle_deg: Optional[float] = None
    center_fix: str = ""
    center_region: str = ""

    @property
    def missed_point(self) -> bool:
        """Четвёртый знак описания точки — MAP, конец захода и начало ухода."""
        text = self.description
        return len(text) >= 4 and text[3] == "M"

    @property
    def fly_over(self) -> bool:
        text = self.description
        return len(text) >= 2 and text[1] in ("Y", "B")


def _put_runway(transition: str) -> str:
    match = _RUNWAY.match((transition or "").strip().upper())
    return match.group(1).upper() if match else ""


def _field(raw: str, start: int, length: int) -> str:
    """Колонки ARINC с 1. Короткий хвост строки — пустое поле."""
    index = start - 1
    if index >= len(raw):
        return ""
    return raw[index:index + length]


def _plain(raw: str, start: int, length: int) -> str:
    return _field(raw, start, length).strip().upper()


def _number(text: str, scale: float) -> Optional[float]:
    raw = (text or "").strip().upper()
    if not raw or not raw.isdigit():
        return None
    return int(raw) / scale


def _altitude(text: str) -> Optional[float]:
    """Футы. ``FL180`` — эшелон, ``05000`` — футы. Пустое поле — нет ограничения."""
    raw = (text or "").strip().upper()
    if not raw:
        return None
    if raw.startswith("FL") and raw[2:].isdigit():
        return float(int(raw[2:]) * 100)
    if raw.lstrip("-").isdigit():
        return float(int(raw))
    return None


def _course(text: str) -> tuple[Optional[float], bool]:
    """Курс в градусах и признак истинного. ``T090`` — истинный 90, ``1650`` — 165.0°."""
    raw = (text or "").strip().upper()
    if not raw:
        return None, False
    true = raw.startswith("T")
    body = raw[1:] if true else raw
    if not body.isdigit():
        return None, False
    value = float(int(body)) if true else int(body) / 10.0
    return value % 360.0, true


def _distance(text: str) -> tuple[Optional[float], Optional[float]]:
    """Дальность в м. милях или время в минутах. ``T`` в первом знаке — время."""
    raw = (text or "").strip().upper()
    if not raw:
        return None, None
    if raw.startswith("T"):
        minutes = _number(raw[1:], 10.0)
        return None, minutes
    return _number(raw, 10.0), None


def _vertical_angle(text: str) -> Optional[float]:
    """Градусы. Минус — снижение. ``-300`` — −3.00°."""
    raw = (text or "").strip().upper()
    if not raw:
        return None
    sign = -1.0 if raw.startswith("-") else 1.0
    body = raw[1:] if raw[0] in "+-" else raw
    if not body.isdigit():
        return None
    return sign * int(body) / 100.0


def parse_cifp_line(line: str) -> Optional[ProcedureLeg]:
    raw = line.rstrip("\n\r")
    if len(raw) < 49 or raw[0] != "S" or raw[4] != "P":
        return None
    kind = KIND.get(raw[5])
    if not kind:
        return None
    # Колонка 39: 2–9 — продолжение. Путь и ограничения там другие.
    continuation = _field(raw, 39, 1).strip()
    if continuation.isdigit() and continuation not in ("0", "1"):
        return None
    path = _plain(raw, 48, 2)
    if path not in PATH_TERMS:
        return None
    airport = _plain(raw, 7, 4)
    ident = _plain(raw, 14, 6)
    if not airport or not ident:
        return None
    transition = _plain(raw, 21, 5)
    seq_text = _field(raw, 27, 3).strip()
    try:
        seq = int(seq_text) if seq_text else 0
    except ValueError:
        seq = 0
    course, course_true = _course(_field(raw, 71, 4))
    distance_nm, distance_min = _distance(_field(raw, 75, 4))
    turn = _plain(raw, 44, 1)
    if turn not in ("L", "R", "E"):
        turn = ""
    speed_desc = _plain(raw, 118, 1)
    if speed_desc not in ("+", "-"):
        speed_desc = ""
    return ProcedureLeg(
        airport=airport,
        kind=kind,
        ident=ident,
        route_type=_plain(raw, 20, 1),
        transition=transition,
        runway=_put_runway(transition),
        seq=seq,
        fix=_plain(raw, 30, 5),
        path_term=path,
        fix_region=_plain(raw, 35, 2),
        description=_field(raw, 40, 4).upper(),
        turn=turn,
        recommended_navaid=_plain(raw, 51, 4),
        arc_radius_nm=_number(_field(raw, 57, 6), 1000.0),
        theta_deg=_number(_field(raw, 63, 4), 10.0),
        rho_nm=_number(_field(raw, 67, 4), 10.0),
        course_deg=course,
        course_true=course_true,
        distance_nm=distance_nm,
        distance_min=distance_min,
        alt_desc=_plain(raw, 83, 1),
        alt1_ft=_altitude(_field(raw, 85, 5)),
        alt2_ft=_altitude(_field(raw, 90, 5)),
        speed_kt=_number(_field(raw, 100, 3), 1.0),
        speed_desc=speed_desc,
        vertical_angle_deg=_vertical_angle(_field(raw, 103, 4)),
        center_fix=_plain(raw, 107, 5),
        center_region=_plain(raw, 113, 2),
    )


def _put(slots: List[str], start: int, text: str, width: int) -> None:
    body = (text or "")[:width]
    for offset, char in enumerate(body):
        slots[start - 1 + offset] = char


def format_cifp_line(
    *,
    airport: str,
    kind: str,
    ident: str,
    route_type: str,
    transition: str = "",
    seq: int = 10,
    fix: str = "",
    path_term: str = "TF",
    region: str = "UU",
    fix_region: str = "",
    description: str = "",
    turn: str = "",
    arc_radius_nm: Optional[float] = None,
    course_deg: Optional[float] = None,
    course_true: bool = False,
    distance_nm: Optional[float] = None,
    alt_desc: str = "",
    alt1_ft: Optional[float] = None,
    alt2_ft: Optional[float] = None,
    speed_kt: Optional[float] = None,
    speed_desc: str = "",
    vertical_angle_deg: Optional[float] = None,
    center_fix: str = "",
    center_region: str = "",
) -> str:
    """Собрать первичную запись той же раскладки, что читает ``parse_cifp_line``.

    Учебные файлы в репозитории — синтетика. Живой цикл X-Plane сюда не копируется.
    """
    slots = [" "] * _RECORD_LEN
    slots[0] = "S"
    slots[4] = "P"
    slots[5] = KIND_CODE[kind]
    _put(slots, 7, f"{airport.upper():<4}", 4)
    _put(slots, 11, f"{region.upper():<2}", 2)
    _put(slots, 14, f"{ident.upper():<6}", 6)
    slots[19] = (route_type or " ")[:1]
    _put(slots, 21, f"{transition.upper():<5}", 5)
    _put(slots, 27, f"{int(seq):03d}", 3)
    _put(slots, 30, f"{fix.upper():<5}", 5)
    _put(slots, 35, f"{fix_region.upper():<2}", 2)
    _put(slots, 40, f"{description.upper():<4}", 4)
    if turn:
        slots[43] = turn.upper()[:1]
    _put(slots, 48, path_term.upper(), 2)
    if arc_radius_nm is not None:
        _put(slots, 57, f"{int(round(arc_radius_nm * 1000)):06d}", 6)
    if course_deg is not None:
        if course_true:
            _put(slots, 71, f"T{int(round(course_deg)) % 360:03d}", 4)
        else:
            _put(slots, 71, f"{int(round(course_deg * 10)) % 3600:04d}", 4)
    if distance_nm is not None:
        _put(slots, 75, f"{int(round(distance_nm * 10)):04d}", 4)
    if alt_desc:
        slots[82] = alt_desc[:1]
    if alt1_ft is not None:
        _put(slots, 85, _format_altitude(alt1_ft), 5)
    if alt2_ft is not None:
        _put(slots, 90, _format_altitude(alt2_ft), 5)
    if speed_kt is not None:
        _put(slots, 100, f"{int(round(speed_kt)):03d}", 3)
    if vertical_angle_deg is not None:
        scaled = int(round(vertical_angle_deg * 100))
        _put(slots, 103, f"{scaled:+04d}" if scaled < 0 else f"{scaled:04d}", 4)
    if center_fix:
        _put(slots, 107, f"{center_fix.upper():<5}", 5)
    if center_region:
        _put(slots, 113, f"{center_region.upper():<2}", 2)
    if speed_desc:
        slots[117] = speed_desc[:1]
    return "".join(slots)


def _format_altitude(feet: float) -> str:
    value = int(round(feet))
    if value >= 1000 and value % 100 == 0 and value // 100 <= 999:
        level = value // 100
        if level >= 30:
            return f"FL{level:03d}"
    return f"{value:05d}"


def parse_cifp_text(text: str) -> List[ProcedureLeg]:
    return [row for row in (parse_cifp_line(line) for line in text.splitlines()) if row]


def parse_cifp_file(path) -> Iterator[ProcedureLeg]:
    with open(path, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            row = parse_cifp_line(line)
            if row:
                yield row


def iter_cifp_paths(folder) -> Iterable:
    if folder is None or not folder.is_dir():
        return []
    return sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() == ".dat")
