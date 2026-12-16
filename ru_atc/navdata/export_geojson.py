"""Выгрузка SID, STAR или захода в GeoJSON.

Примеры:

* учебный комплект из репозитория::

    python -m ru_atc.navdata.export_geojson --airport UUEE --runway 24C --kind sid --out uuee_24c_sid.geojson

    python -m ru_atc.navdata.export_geojson --airport UUEE --runway 24C --kind approach --out uuee_24c_ils.geojson

* корень X-Plane 12 (ищется ``Custom Data/CIFP``, иначе ``Resources/default data/CIFP``)::

    python -m ru_atc.navdata.export_geojson --airport UUEE --runway 24C --kind sid --xplane "D:\\X-Plane 12" --out uuee_24c_sid.geojson

    python -m ru_atc.navdata.export_geojson --airport UUEE --runway 24C --kind approach --xplane "D:\\X-Plane 12" --out uuee_24c_ils.geojson

* один файл ``<ICAO>.dat`` (формат ``SID:``/``APPCH:`` или запись ARINC 424)::

    python -m ru_atc.navdata.export_geojson --airport UUEE --runway 24C --kind sid --cifp "D:\\X-Plane 12\\Custom Data\\CIFP\\UUEE.dat" --out uuee_24c_sid.geojson

Без ``--mag-var`` склонение берётся из пары порогов ``RWY:`` (истинный курс
минус магнитный, восток — плюс). Для Москвы это около +11. Файл открывается
на https://geojson.io. Линия ``path`` — схема, ``flare`` — выравнивание,
``rollout`` — точка за порогом, линия ``missed`` — уход.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .parse_cifp import parse_cifp_records
from .sources import collect_sources
from .trajectory import (
    bundled_cifp_dir,
    export_procedure,
    load_airport,
    load_xplane_airport,
    variation_from_runways,
    write_geojson,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GeoJSON траектории SID, STAR и захода из CIFP")
    parser.add_argument("--airport", required=True, help="ICAO аэродрома, например UUEE")
    parser.add_argument("--runway", required=True, help="конец ВПП, например 24C")
    parser.add_argument("--kind", required=True, choices=("sid", "star", "approach"))
    parser.add_argument("--procedure", default="", help="имя схемы, если не выбирать по направлению")
    parser.add_argument("--direction", type=float, default=None, help="направление рейса, градусы")
    parser.add_argument("--out", required=True, help="куда писать .geojson")
    parser.add_argument("--cifp", help="файл или каталог CIFP; без флага — data/cifp")
    parser.add_argument("--fixes", help="earth_fix.dat")
    parser.add_argument("--nav", help="earth_nav.dat")
    parser.add_argument("--apt", help="apt.dat с этим аэродромом")
    parser.add_argument("--xplane", help="корень X-Plane 12 или папка с CIFP")
    parser.add_argument(
        "--mag-var", type=float, default=None,
        help="склонение, градусы на восток; без флага — из пары порогов RWY:",
    )
    args = parser.parse_args(argv)
    airport = args.airport.upper()
    try:
        mag = args.mag_var
        if mag is None:
            mag = _variation(args, airport)
        if mag is None:
            mag = 0.0
        legs, fixes, runways = _load(args, airport, mag)
        path = export_procedure(
            airport=airport,
            kind=args.kind,
            runway=args.runway,
            legs=legs,
            fixes=fixes,
            runways=runways,
            direction_deg=args.direction,
            mag_var_deg=mag,
            procedure=args.procedure,
        )
    except (OSError, ValueError) as exc:
        print(f"Не собрано: {exc}", file=sys.stderr)
        return 2
    out = Path(args.out)
    write_geojson(path, out)
    print(
        f"{path.airport} {path.kind} {path.ident} ВПП {path.runway}: "
        f"{len(path.points)} точек, уход {len(path.missed)}, склонение {mag:+.1f}° → {out}"
    )
    return 0


def _cifp_file(args, airport: str) -> Path | None:
    """Файл схемы: явный ``--cifp``, иначе CIFP внутри корня X-Plane, иначе учебный."""
    if args.cifp:
        cifp = Path(args.cifp)
        if cifp.is_dir():
            cifp = cifp / f"{airport}.dat"
        return cifp if cifp.is_file() else None
    if args.xplane:
        root = Path(args.xplane)
        # Можно указать и корень сима, и саму папку CIFP.
        folders = []
        if (root / "Resources").is_dir() or (root / "Custom Data").is_dir() or (root / "X-Plane.exe").is_file():
            folders.extend(collect_sources(root).cifp_dirs)
        else:
            folders.append(root)
        for folder in folders:
            candidate = folder / f"{airport}.dat"
            if candidate.is_file():
                return candidate
        return None
    bundled = bundled_cifp_dir() / f"{airport}.dat"
    return bundled if bundled.is_file() else None


def _variation(args, airport: str) -> float | None:
    path = _cifp_file(args, airport)
    if path is None:
        return None
    _legs, records = parse_cifp_records(path.read_text(encoding="utf-8-sig", errors="replace"), airport)
    return variation_from_runways(records)


def _load(args, airport: str, mag_var: float):
    if args.xplane and not args.cifp:
        root = Path(args.xplane)
        if (root / "Resources").is_dir() or (root / "Custom Data").is_dir() or (root / "X-Plane.exe").is_file():
            loaded = load_xplane_airport(root, airport, mag_var)
            if loaded is None:
                raise ValueError(f"в {args.xplane} нет CIFP {airport}")
            return loaded
        # Папка, где уже лежит <ICAO>.dat, без корня сима.
        args = argparse.Namespace(**{**vars(args), "cifp": str(root), "xplane": None})
    if args.cifp or (args.xplane and not args.cifp):
        cifp = _cifp_file(args, airport)
        if cifp is None:
            raise ValueError(f"нет файла CIFP {airport}")
        fix_paths = [Path(args.fixes)] if args.fixes else []
        nav_paths = [Path(args.nav)] if args.nav else []
        apt_paths = [Path(args.apt)] if args.apt else []
        table = cifp.parent / "runways.txt"
        return load_airport(
            airport, cifp,
            fix_paths=fix_paths,
            nav_paths=nav_paths,
            apt_paths=apt_paths,
            runway_table=table if table.is_file() else None,
            mag_var_deg=mag_var,
        )
    folder = bundled_cifp_dir()
    path = folder / f"{airport}.dat"
    if not path.is_file():
        raise ValueError(f"нет учебного CIFP {path}")
    return load_airport(
        airport, path,
        fix_paths=[folder / "fixes.dat"],
        runway_table=folder / "runways.txt",
    )


if __name__ == "__main__":
    raise SystemExit(main())
