"""Учебные CIFP четырёх аэродромов. Это не AIP и не цикл X-Plane.

Координаты порогов взяты из уже лежащих в репозитории выдержек
Scenery Gateway (GPL-2). Схемы выдуманы: по одному SID, STAR и ILS
на каждый конец, чтобы путь строился без файла симулятора.
У UUEE 24C набор повторяет круг headless-рейса, чтобы фазы
долетали до стоянки. Дуга RF, DF и VI стоят на других концах.
"""
from __future__ import annotations

from pathlib import Path

from ..airspace import bearing_deg, destination
from ..traffic.kinematics import approach_altitude_ft
from ..traffic.pattern import (
    ELEV_FT,
    FINAL_M,
    RECIP_HDG,
    RIGHT_HDG,
    RUNWAY_HDG,
    THR_06C,
    THR_24C,
)
from .parse_cifp import format_cifp_line

NM_KM = 1.852

# (аэропорт, высота, регион, пары концов (имя, широта, долгота))
_PAIRS = {
    "UUEE": (628.0, "UU", (
        (("06L", 55.98096944, 37.32893611), ("24R", 55.98839167, 37.37846389)),
        (("06C", 55.96980833, 37.38690556), ("24C", 55.97802222, 37.44188611)),
        (("06R", 55.96715000, 37.38654167), ("24L", 55.97570278, 37.44380278)),
    )),
    "UUDD": (593.0, "UU", (
        (("14", 55.42463300, 37.91183300), ("32", 55.39643600, 37.94580300)),
        (("14L", 55.41695000, 37.91534400), ("32R", 55.39937500, 37.93646400)),
        (("14R", 55.42106100, 37.87213900), ("32L", 55.39511700, 37.90334400)),
    )),
    "UUWW": (685.0, "UU", (
        (("01", 55.58656389, 37.25760833), ("19", 55.61178889, 37.27688333)),
        (("06", 55.58645278, 37.23866389), ("24", 55.59805000, 37.29025833)),
    )),
    "ULLI": (79.0, "UL", (
        (("10R", 59.79991666, 30.21833300), ("28L", 59.79032500, 30.28291100)),
        (("10L", 59.80974400, 30.24540300), ("28R", 59.80110000, 30.30345000)),
    )),
}

_RF = {("UUEE", "06L"), ("UUDD", "14L"), ("UUWW", "06"), ("ULLI", "10L")}
_VI = {("UUWW", "24")}
_DF = {("UUDD", "14R")}
_HEADER = (
    "# Synthetic CIFP for tests and the headless pattern.\n"
    "# Not an official procedure. Not copied from X-Plane, AIP or Jeppesen.\n"
    "# Runway thresholds are the GPL scenery extracts already in this repo.\n"
)


def _at(lat: float, lon: float, dist_m: float, heading: float) -> tuple[float, float]:
    return destination(lat, lon, heading, dist_m / 1000.0)


def _ends() -> list[tuple[str, str, float, float, float, float, str]]:
    """Конец: аэропорт, имя, широта, долгота, курс взлёта, высота, регион."""
    rows = []
    for airport, (elev, region, pairs) in _PAIRS.items():
        for left, right in pairs:
            rows.append((airport, left[0], left[1], left[2],
                         bearing_deg(left[1], left[2], right[1], right[2]), elev, region))
            rows.append((airport, right[0], right[1], right[2],
                         bearing_deg(right[1], right[2], left[1], left[2]), elev, region))
    # 24C держим в точности как круг в pattern.py, не пересчитывая порог.
    rows = [row for row in rows if not (row[0] == "UUEE" and row[1] in ("24C", "06C"))]
    rows.append(("UUEE", "24C", THR_24C[0], THR_24C[1], RUNWAY_HDG, ELEV_FT, "UU"))
    rows.append(("UUEE", "06C", THR_06C[0], THR_06C[1],
                 bearing_deg(THR_06C[0], THR_06C[1], THR_24C[0], THR_24C[1]), ELEV_FT, "UU"))
    return rows


def _fix(name: str, lat: float, lon: float, airport: str, region: str) -> str:
    return f" {lat:12.8f}  {lon:12.8f}  {name:<5} {airport} {region} {name}\n"


def render_bundle() -> dict[str, str]:
    """Имя файла → текст. Ключи: ``UUEE.dat`` и общие ``fixes.dat``, ``runways.txt``."""
    ends = _ends()
    fixes: list[str] = [
        "I\n",
        "1200 Version - data cycle 0000, build 20261216, metadata FixXP1200. Synthetic.\n",
        "\n",
    ]
    runways = ["# airport ident lat lon heading_true elev_ft\n"]
    by_airport: dict[str, list[str]] = {code: [_HEADER] for code in _PAIRS}
    seen: set[str] = set()

    def add_fix(name: str, lat: float, lon: float, airport: str, region: str) -> None:
        if name in seen:
            return
        seen.add(name)
        fixes.append(_fix(name, lat, lon, airport, region))

    for airport, ident, lat, lon, heading, elev, region in ends:
        add_fix(f"RW{ident}", lat, lon, airport, region)
        runways.append(
            f"{airport} {ident} {lat:.8f} {lon:.8f} {heading:.5f} {elev:.1f}\n")
        _procedures(by_airport[airport], add_fix, airport, ident, lat, lon, heading, elev, region)

    fixes.append("99\n")
    out = {f"{code}.dat": "".join(lines) for code, lines in by_airport.items()}
    out["fixes.dat"] = "".join(fixes)
    out["runways.txt"] = "".join(runways)
    return out


def write_bundle(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for name, text in render_bundle().items():
        (folder / name).write_text(text, encoding="utf-8")


def _line(airport: str, region: str, **kwargs) -> str:
    return format_cifp_line(airport=airport, region=region, fix_region=region, **kwargs) + "\n"


def _procedures(lines, add_fix, airport, ident, lat, lon, heading, elev, region) -> None:
    recip = (heading + 180.0) % 360.0
    sid = f"S{ident}"
    star = f"T{ident}"
    app = f"I{ident}"
    transition = f"RW{ident}"
    pattern = airport == "UUEE" and ident == "24C"
    if pattern:
        _pattern_sid(lines, add_fix, airport, region, sid, transition, lat, lon)
        _pattern_star(lines, add_fix, airport, region, star, transition, lat, lon, elev)
    elif (airport, ident) in _RF:
        _rf_sid(lines, add_fix, airport, region, sid, transition, ident, lat, lon, heading)
        _simple_star(lines, add_fix, airport, region, star, transition, ident, lat, lon, recip, elev)
    elif (airport, ident) in _VI:
        _vi_sid(lines, add_fix, airport, region, sid, transition, ident, lat, lon, heading)
        _simple_star(lines, add_fix, airport, region, star, transition, ident, lat, lon, recip, elev)
    elif (airport, ident) in _DF:
        _df_sid(lines, add_fix, airport, region, sid, transition, ident, lat, lon, heading)
        _simple_star(lines, add_fix, airport, region, star, transition, ident, lat, lon, recip, elev)
    else:
        _basic_sid(lines, add_fix, airport, region, sid, transition, ident, lat, lon, heading, elev)
        _simple_star(lines, add_fix, airport, region, star, transition, ident, lat, lon, recip, elev)
    _approach(lines, add_fix, airport, region, app, ident, lat, lon, heading, recip, elev, pattern)


def _pattern_sid(lines, add_fix, airport, region, sid, transition, lat, lon) -> None:
    climb = _at(lat, lon, 7000.0, RUNWAY_HDG)
    toc = _at(lat, lon, 14000.0, RUNWAY_HDG)
    cross = _at(toc[0], toc[1], 10000.0, RIGHT_HDG)
    downwind = _at(cross[0], cross[1], 13000.0, RECIP_HDG)
    ahead = _at(lat, lon, 25000.0, RUNWAY_HDG)
    for name, point in (
        ("C24C", climb), ("D24C", toc), ("X24C", cross), ("W24C", downwind), ("E24C", ahead),
    ):
        add_fix(name, point[0], point[1], airport, region)
    lines.append(_line(
        airport, region, kind="sid", ident=sid, route_type="4", transition=transition,
        seq=10, fix="RW24C", path_term="IF", description="E   "))
    lines.append(_line(
        airport, region, kind="sid", ident=sid, route_type="4", transition=transition,
        seq=20, fix="C24C", path_term="TF", alt1_ft=2500, speed_kt=210, speed_desc="-"))
    lines.append(_line(
        airport, region, kind="sid", ident=sid, route_type="4", transition=transition,
        seq=30, fix="D24C", path_term="TF", alt1_ft=4000))
    lines.append(_line(
        airport, region, kind="sid", ident=sid, route_type="6", transition="CIRC",
        seq=10, fix="X24C", path_term="TF", alt1_ft=4000))
    lines.append(_line(
        airport, region, kind="sid", ident=sid, route_type="6", transition="CIRC",
        seq=20, fix="W24C", path_term="TF", alt1_ft=4000))
    lines.append(_line(
        airport, region, kind="sid", ident=sid, route_type="6", transition="ENRT",
        seq=10, fix="E24C", path_term="TF", alt1_ft=4000))


def _pattern_star(lines, add_fix, airport, region, star, transition, lat, lon, elev) -> None:
    final = _at(lat, lon, FINAL_M, RECIP_HDG)
    abeam = _at(final[0], final[1], 10000.0, RIGHT_HDG)
    add_fix("F24C", final[0], final[1], airport, region)
    add_fix("B24C", abeam[0], abeam[1], airport, region)
    lines.append(_line(
        airport, region, kind="star", ident=star, route_type="4", transition="BASE",
        seq=10, fix="B24C", path_term="TF", alt1_ft=3400))
    lines.append(_line(
        airport, region, kind="star", ident=star, route_type="6", transition=transition,
        seq=10, fix="F24C", path_term="TF",
        alt1_ft=round(approach_altitude_ft(FINAL_M, elev))))


def _basic_sid(lines, add_fix, airport, region, sid, transition, ident, lat, lon, heading, elev) -> None:
    far = _at(lat, lon, 15000.0, heading)
    enroute = _at(lat, lon, 25000.0, heading)
    add_fix(f"D{ident}", far[0], far[1], airport, region)
    add_fix(f"E{ident}", enroute[0], enroute[1], airport, region)
    between = airport == "UUEE" and ident == "06R"
    lines.append(_line(
        airport, region, kind="sid", ident=sid, route_type="4", transition=transition,
        seq=10, fix=f"RW{ident}", path_term="IF"))
    lines.append(_line(
        airport, region, kind="sid", ident=sid, route_type="4", transition=transition,
        seq=20, path_term="CA", course_deg=heading, course_true=True,
        alt1_ft=3000, speed_kt=200, speed_desc="-"))
    alt_kwargs = {"alt_desc": "B", "alt1_ft": 6000, "alt2_ft": 4000} if between else {"alt1_ft": 4000}
    lines.append(_line(
        airport, region, kind="sid", ident=sid, route_type="4", transition=transition,
        seq=30, fix=f"D{ident}", path_term="TF", **alt_kwargs))
    lines.append(_line(
        airport, region, kind="sid", ident=sid, route_type="6", transition="ENRT",
        seq=10, fix=f"E{ident}", path_term="TF", alt_desc="+", alt1_ft=4000))


def _rf_sid(lines, add_fix, airport, region, sid, transition, ident, lat, lon, heading) -> None:
    radius_km = 2.5 * NM_KM
    start = _at(lat, lon, 6000.0, heading)
    center = destination(start[0], start[1], (heading + 90.0) % 360.0, radius_km)
    end_bearing = heading % 360.0
    end = destination(center[0], center[1], end_bearing, radius_km)
    ahead = destination(end[0], end[1], (heading + 90.0) % 360.0, 8.0)
    add_fix(f"S{ident}", start[0], start[1], airport, region)
    add_fix(f"O{ident}", center[0], center[1], airport, region)
    add_fix(f"R{ident}", end[0], end[1], airport, region)
    add_fix(f"E{ident}", ahead[0], ahead[1], airport, region)
    lines.append(_line(
        airport, region, kind="sid", ident=sid, route_type="4", transition=transition,
        seq=10, fix=f"RW{ident}", path_term="IF"))
    lines.append(_line(
        airport, region, kind="sid", ident=sid, route_type="4", transition=transition,
        seq=20, fix=f"S{ident}", path_term="TF", alt1_ft=3000))
    lines.append(_line(
        airport, region, kind="sid", ident=sid, route_type="4", transition=transition,
        seq=30, fix=f"R{ident}", path_term="RF", turn="R",
        arc_radius_nm=2.5, center_fix=f"O{ident}", center_region=region, alt1_ft=4000))
    lines.append(_line(
        airport, region, kind="sid", ident=sid, route_type="6", transition="ENRT",
        seq=10, fix=f"E{ident}", path_term="TF"))


def _vi_sid(lines, add_fix, airport, region, sid, transition, ident, lat, lon, heading) -> None:
    # Курс VI — вдоль ВПП. Следующий CF пересекает этот луч в 8 км.
    fix = destination(*_at(lat, lon, 8000.0, heading), (heading + 90.0) % 360.0, 6.0)
    ahead = destination(fix[0], fix[1], (heading + 90.0) % 360.0, 6.0)
    add_fix(f"K{ident}", fix[0], fix[1], airport, region)
    add_fix(f"E{ident}", ahead[0], ahead[1], airport, region)
    lines.append(_line(
        airport, region, kind="sid", ident=sid, route_type="4", transition=transition,
        seq=10, fix=f"RW{ident}", path_term="IF"))
    lines.append(_line(
        airport, region, kind="sid", ident=sid, route_type="4", transition=transition,
        seq=20, path_term="VI", course_deg=heading, course_true=True))
    lines.append(_line(
        airport, region, kind="sid", ident=sid, route_type="4", transition=transition,
        seq=30, fix=f"K{ident}", path_term="CF", course_deg=(heading + 90.0) % 360.0,
        course_true=True, alt1_ft=3000))
    lines.append(_line(
        airport, region, kind="sid", ident=sid, route_type="6", transition="ENRT",
        seq=10, fix=f"E{ident}", path_term="TF"))


def _df_sid(lines, add_fix, airport, region, sid, transition, ident, lat, lon, heading) -> None:
    along = _at(lat, lon, 8000.0, heading)
    side = destination(along[0], along[1], (heading + 90.0) % 360.0, 5.0)
    ahead = _at(lat, lon, 20000.0, heading)
    add_fix(f"D{ident}", along[0], along[1], airport, region)
    add_fix(f"Z{ident}", side[0], side[1], airport, region)
    add_fix(f"E{ident}", ahead[0], ahead[1], airport, region)
    lines.append(_line(
        airport, region, kind="sid", ident=sid, route_type="4", transition=transition,
        seq=10, fix=f"RW{ident}", path_term="IF"))
    lines.append(_line(
        airport, region, kind="sid", ident=sid, route_type="4", transition=transition,
        seq=20, fix=f"D{ident}", path_term="TF", alt1_ft=2500))
    lines.append(_line(
        airport, region, kind="sid", ident=sid, route_type="4", transition=transition,
        seq=30, fix=f"Z{ident}", path_term="DF", alt_desc="+", alt1_ft=3500))
    lines.append(_line(
        airport, region, kind="sid", ident=sid, route_type="6", transition="ENRT",
        seq=10, fix=f"E{ident}", path_term="TF"))


def _simple_star(lines, add_fix, airport, region, star, transition, ident, lat, lon, recip, elev) -> None:
    entry = _at(lat, lon, 18000.0, recip)
    final = _at(lat, lon, 10000.0, recip)
    add_fix(f"N{ident}", entry[0], entry[1], airport, region)
    add_fix(f"F{ident}", final[0], final[1], airport, region)
    lines.append(_line(
        airport, region, kind="star", ident=star, route_type="4", transition="ENTR",
        seq=10, fix=f"N{ident}", path_term="TF", alt1_ft=4500))
    lines.append(_line(
        airport, region, kind="star", ident=star, route_type="6", transition=transition,
        seq=10, fix=f"F{ident}", path_term="TF",
        alt1_ft=round(approach_altitude_ft(10000.0, elev))))


def _approach(lines, add_fix, airport, region, app, ident, lat, lon, heading, recip, elev, pattern: bool) -> None:
    dist = FINAL_M if pattern else 10000.0
    final = _at(lat, lon, dist, recip)
    fix = "F24C" if pattern else f"F{ident}"
    add_fix(fix, final[0], final[1], airport, region)
    lines.append(_line(
        airport, region, kind="approach", ident=app, route_type="I",
        seq=10, fix=fix, path_term="IF",
        alt1_ft=round(approach_altitude_ft(dist, elev))))
    lines.append(_line(
        airport, region, kind="approach", ident=app, route_type="I",
        seq=20, fix=f"RW{ident}", path_term="CF", description="G  M",
        course_deg=heading, course_true=True, vertical_angle_deg=-3.0))
    lines.append(_line(
        airport, region, kind="approach", ident=app, route_type="Z",
        seq=10, path_term="VA", course_deg=heading, course_true=True,
        alt1_ft=3000, alt_desc="+"))


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[2] / "data" / "cifp"
    write_bundle(root)
    print(root)
