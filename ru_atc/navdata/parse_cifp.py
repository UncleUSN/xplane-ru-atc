"""Процедуры CIFP.

Живой файл X-Plane 12 (``Custom Data/CIFP/<ICAO>.dat`` и
``Resources/default data/CIFP/<ICAO>.dat``) — это CIFP1102/1250:
строка начинается с ``SID:``, ``STAR:``, ``APPCH:`` или ``RWY:``,
поля через запятую, хвост после ``;`` и лишние поля в конце не мешают.
Единицы — как в ARINC 424.20: курс и тета в десятых градуса, радиус дуги
в тысячных м. мили, rho и дальность в десятых м. мили, высота в футах
или ``FLxxx``, скорость в узлах, вертикальный угол в сотых градуса.

``Custom Data/FAACIFP18`` и учебные файлы репозитория — первичные записи
ARINC 424 на 132 символа (секция P, подсекции D/E/F). Продолжение
(цифра 2–9 в колонке 39) путь не несёт и пропускается. Неизвестный
двухбуквенный путь не выбрасывается: его упростит построитель.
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
    theta_true: bool = False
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
        return self._desc(3) == "M"

    @property
    def missed_leg(self) -> bool:
        """Третий знак ``M`` — уже первый участок ухода, не точка MAP."""
        return self._desc(2) == "M"

    @property
    def fly_over(self) -> bool:
        """Второй знак ``Y`` — пролёт над точкой. ``B`` — конец участка схемы, не пролёт."""
        return self._desc(1) == "Y"

    def _desc(self, index: int) -> str:
        text = self.description or ""
        return text[index] if len(text) > index else " "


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
    if "." in raw:
        try:
            return float(raw)
        except ValueError:
            return None
    sign = -1.0 if raw.startswith("-") else 1.0
    body = raw[1:] if raw[0] in "+-" else raw
    if not body.isdigit():
        return None
    return sign * int(body) / 100.0


def _scaled(text: str, scale: float) -> Optional[float]:
    """Целое поле ARINC делится на ``scale``. Уже десятичное число берётся как есть."""
    raw = (text or "").strip().upper()
    if not raw:
        return None
    if "." in raw:
        try:
            return float(raw)
        except ValueError:
            return None
    if not raw.isdigit():
        return None
    return int(raw) / scale


def _altitude(text: str) -> Optional[float]:
    """Футы. ``FL180`` — эшелон, ``05000`` — футы. Знак в самом поле не делает высоту отрицательной."""
    raw = (text or "").strip().upper()
    if not raw:
        return None
    if raw.startswith("FL") and raw[2:].isdigit():
        return float(int(raw[2:]) * 100)
    if raw[0] in "+-" and raw[1:].isdigit():
        return float(int(raw[1:]))
    if raw.isdigit():
        return float(int(raw))
    return None


# Поля SID/STAR/APPCH после двоеточия, CIFP1102/1250, с нуля.
# Спецификация Laminar: колонки ARINC 424.20, переставленные и разделённые запятой.
_XP_KIND = {"SID": "sid", "STAR": "star", "APPCH": "approach"}
_XP_IGNORE = {"RWY", "PRDAT", "HSID", "HSTAR", "HAPPCH", "HPRDAT"}
_F_SEQ, _F_ROUTE, _F_IDENT, _F_TRANS = 0, 1, 2, 3
_F_FIX, _F_REGION, _F_DESC, _F_TURN = 4, 5, 8, 9
_F_PATH, _F_NAVAID = 11, 13
_F_RADIUS, _F_THETA, _F_RHO = 17, 18, 19
_F_COURSE, _F_DIST = 20, 21
_F_ALT_DESC, _F_ALT1, _F_ALT2 = 22, 23, 24
_F_SPEED_DESC, _F_SPEED, _F_VANG = 26, 27, 28
_F_CENTER, _F_CENTER_REGION = 30, 31


@dataclass(frozen=True)
class CifpRunway:
    """Порог из записи ``RWY:``. Курс магнитный, если в поле нет буквы T."""

    ident: str
    lat: Optional[float] = None
    lon: Optional[float] = None
    bearing_deg: Optional[float] = None
    bearing_true: bool = False
    tch_ft: Optional[float] = None


def _cell(fields: List[str], index: int) -> str:
    if index < 0 or index >= len(fields):
        return ""
    return fields[index]


def _arinc_lat(text: str) -> Optional[float]:
    """``N55480880`` — 55°48′08.80″. Девять знаков: полушарие, градусы, минуты, секунды, сотые."""
    raw = (text or "").strip().upper()
    if len(raw) < 9 or raw[0] not in "NS":
        return None
    body = raw[1:9]
    if not body.isdigit():
        return None
    deg, minutes, sec, hundredths = int(body[0:2]), int(body[2:4]), int(body[4:6]), int(body[6:8])
    if deg > 90 or minutes >= 60 or sec >= 60:
        return None
    value = deg + minutes / 60.0 + (sec + hundredths / 100.0) / 3600.0
    return -value if raw[0] == "S" else value


def _arinc_lon(text: str) -> Optional[float]:
    """``E037263078`` — 37°26′30.78″. Десять знаков, градусы — три цифры."""
    raw = (text or "").strip().upper()
    if len(raw) < 10 or raw[0] not in "EW":
        return None
    body = raw[1:10]
    if not body.isdigit():
        return None
    deg, minutes, sec, hundredths = int(body[0:3]), int(body[3:5]), int(body[5:7]), int(body[7:9])
    if deg > 180 or minutes >= 60 or sec >= 60:
        return None
    value = deg + minutes / 60.0 + (sec + hundredths / 100.0) / 3600.0
    return -value if raw[0] == "W" else value


def _bearing(text: str) -> tuple[Optional[float], bool]:
    """Курс порога. Четыре цифры — десятые, три — целые градусы, ``T`` — истинный."""
    raw = (text or "").strip().upper()
    if not raw:
        return None, False
    true = raw.startswith("T")
    body = raw[1:] if true else raw
    if not body.isdigit():
        return None, False
    if true or len(body) <= 3:
        return float(int(body)) % 360.0, true
    return (int(body) / 10.0) % 360.0, False


def _tch(text: str) -> Optional[float]:
    """Высота пролёта порога, футы. Поле 5.68. Вне 10–200 футов это не TCH."""
    raw = (text or "").strip()
    if not raw or not raw.isdigit():
        return None
    value = int(raw)
    if 10 <= value <= 200:
        return float(value)
    return None


def _parse_xp_leg(payload: str, kind: str, airport: str) -> Optional[ProcedureLeg]:
    """Одна схема. Группа после ``;`` и поля длиннее спецификации отбрасываются."""
    code = (airport or "").strip().upper()
    if len(code) != 4:
        return None
    fields = payload.split(";", 1)[0].split(",")
    path = _cell(fields, _F_PATH).strip().upper()
    if not re.fullmatch(r"[A-Z]{2}", path):
        return None
    ident = _cell(fields, _F_IDENT).strip().upper()
    if not ident:
        return None
    transition = _cell(fields, _F_TRANS).strip().upper()
    seq_text = _cell(fields, _F_SEQ).strip()
    try:
        seq = int(seq_text) if seq_text else 0
    except ValueError:
        seq = 0
    description = _cell(fields, _F_DESC).upper()
    description = description[:4].ljust(4)
    turn = _cell(fields, _F_TURN).strip().upper()[:1]
    if turn not in ("L", "R", "E"):
        turn = ""
    course, course_true = _course(_cell(fields, _F_COURSE))
    distance_nm, distance_min = _distance(_cell(fields, _F_DIST))
    theta, theta_true = _course(_cell(fields, _F_THETA))
    speed_desc = _cell(fields, _F_SPEED_DESC).strip().upper()[:1]
    if speed_desc not in ("+", "-"):
        speed_desc = ""
    alt_desc = _cell(fields, _F_ALT_DESC).strip().upper()[:1]
    if alt_desc == "@":
        alt_desc = ""
    return ProcedureLeg(
        airport=code,
        kind=kind,
        ident=ident,
        route_type=_cell(fields, _F_ROUTE).strip().upper()[:1],
        transition=transition,
        runway=_put_runway(transition),
        seq=seq,
        fix=_cell(fields, _F_FIX).strip().upper(),
        path_term=path,
        fix_region=_cell(fields, _F_REGION).strip().upper(),
        description=description,
        turn=turn,
        recommended_navaid=_cell(fields, _F_NAVAID).strip().upper(),
        arc_radius_nm=_scaled(_cell(fields, _F_RADIUS), 1000.0),
        theta_deg=theta,
        theta_true=theta_true,
        rho_nm=_scaled(_cell(fields, _F_RHO), 10.0),
        course_deg=course,
        course_true=course_true,
        distance_nm=distance_nm,
        distance_min=distance_min,
        alt_desc=alt_desc,
        alt1_ft=_altitude(_cell(fields, _F_ALT1)),
        alt2_ft=_altitude(_cell(fields, _F_ALT2)),
        speed_kt=_scaled(_cell(fields, _F_SPEED), 1.0),
        speed_desc=speed_desc,
        vertical_angle_deg=_vertical_angle(_cell(fields, _F_VANG)),
        center_fix=_cell(fields, _F_CENTER).strip().upper(),
        center_region=_cell(fields, _F_CENTER_REGION).strip().upper(),
    )


def parse_rwy_line(line: str) -> Optional[CifpRunway]:
    """``RWY:`` — идентификатор, TCH и порог. Широта с долготой часто во второй группе, после ``;``."""
    raw = line.strip()
    if not raw.upper().startswith("RWY:"):
        return None
    groups = raw.split(":", 1)[1].split(";")
    fields = groups[0].split(",") if groups else []
    ident = _put_runway(_cell(fields, 0))
    if not ident:
        return None
    lat = lon = None
    bearing: Optional[float] = None
    true = False
    extra = groups[1].split(",") if len(groups) > 1 else []
    if len(extra) >= 2:
        lat = _arinc_lat(extra[0])
        lon = _arinc_lon(extra[1])
        if len(extra) >= 3:
            bearing, true = _bearing(extra[2])
    if lat is None and len(fields) >= 10:
        lat = _arinc_lat(_cell(fields, 8))
        lon = _arinc_lon(_cell(fields, 9))
        if len(fields) >= 11:
            bearing, true = _bearing(_cell(fields, 10))
    return CifpRunway(ident, lat, lon, bearing, true, _tch(_cell(fields, 3)))


def parse_cifp_line(line: str, airport: str = "") -> Optional[ProcedureLeg]:
    raw = line.rstrip("\n\r")
    stripped = raw.strip()
    if not stripped or stripped.startswith("#"):
        return None
    if ":" in raw[:16]:
        head, payload = raw.split(":", 1)
        code = head.strip().upper()
        if code in _XP_KIND:
            return _parse_xp_leg(payload, _XP_KIND[code], airport)
        # RWY, PRDAT, вертолётные HSID и неизвестный код строки — не участок.
        if code.isalpha():
            return None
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
    if not re.fullmatch(r"[A-Z]{2}", path):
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
    theta, theta_true = _course(_field(raw, 63, 4))
    distance_nm, distance_min = _distance(_field(raw, 75, 4))
    turn = _plain(raw, 44, 1)
    if turn not in ("L", "R", "E"):
        turn = ""
    speed_desc = _plain(raw, 118, 1)
    if speed_desc not in ("+", "-"):
        speed_desc = ""
    alt_desc = _plain(raw, 83, 1)
    if alt_desc == "@":
        alt_desc = ""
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
        theta_deg=theta,
        theta_true=theta_true,
        rho_nm=_number(_field(raw, 67, 4), 10.0),
        course_deg=course,
        course_true=course_true,
        distance_nm=distance_nm,
        distance_min=distance_min,
        alt_desc=alt_desc,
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


def parse_cifp_text(text: str, airport: str = "") -> List[ProcedureLeg]:
    return [row for row in (parse_cifp_line(line, airport) for line in text.splitlines()) if row]


def parse_cifp_records(text: str, airport: str = "") -> tuple[List[ProcedureLeg], List[CifpRunway]]:
    """Участки и пороги ``RWY:``. Строка без схемы не роняет разбор."""
    legs: List[ProcedureLeg] = []
    runways: List[CifpRunway] = []
    for line in text.splitlines():
        runway = parse_rwy_line(line)
        if runway is not None:
            runways.append(runway)
            continue
        leg = parse_cifp_line(line, airport)
        if leg is not None:
            legs.append(leg)
    return legs, runways


def parse_cifp_file(path) -> Iterator[ProcedureLeg]:
    stem = getattr(path, "stem", "")
    hint = stem.upper() if isinstance(stem, str) and len(stem) == 4 and stem.isalnum() else ""
    with open(path, encoding="utf-8-sig", errors="replace") as handle:
        for line in handle:
            row = parse_cifp_line(line, hint)
            if row:
                yield row


def iter_cifp_paths(folder) -> Iterable:
    if folder is None or not folder.is_dir():
        return []
    return sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() == ".dat")
