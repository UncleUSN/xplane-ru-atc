"""Выгрузка SID, STAR или захода в GeoJSON.

Примеры:

* учебный комплект из репозитория::

    python -m ru_atc.navdata.export_geojson --airport UUEE --runway 24C --kind sid --out uuee_24c_sid.geojson

    python -m ru_atc.navdata.export_geojson --airport UUEE --runway 24C --kind approach --out uuee_24c_ils.geojson

* живой CIFP X-Plane (курсы в файле магнитные, для Москвы склонение около +11)::

    python -m ru_atc.navdata.export_geojson --airport UUEE --runway 24C --kind sid --xplane "D:\\X-Plane 12" --mag-var 11 --out uuee_24c_sid.geojson

Файл открывается на https://geojson.io. Линия ``path`` — схема, точки несут
высоту и скорость, ``flare`` — выравнивание, линия ``missed`` — уход.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .trajectory import (
    bundled_cifp_dir,
    export_procedure,
    load_airport,
    load_xplane_airport,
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
    parser.add_argument("--xplane", help="корень X-Plane 12")
    parser.add_argument("--mag-var", type=float, default=0.0, help="склонение, градусы на восток")
    args = parser.parse_args(argv)
    airport = args.airport.upper()
    try:
        legs, fixes, runways = _load(args, airport)
        path = export_procedure(
            airport=airport,
            kind=args.kind,
            runway=args.runway,
            legs=legs,
            fixes=fixes,
            runways=runways,
            direction_deg=args.direction,
            mag_var_deg=args.mag_var,
            procedure=args.procedure,
        )
    except (OSError, ValueError) as exc:
        print(f"Не собрано: {exc}", file=sys.stderr)
        return 2
    out = Path(args.out)
    write_geojson(path, out)
    print(
        f"{path.airport} {path.kind} {path.ident} ВПП {path.runway}: "
        f"{len(path.points)} точек, уход {len(path.missed)} → {out}"
    )
    return 0


def _load(args, airport: str):
    if args.xplane:
        loaded = load_xplane_airport(Path(args.xplane), airport)
        if loaded is None:
            raise ValueError(f"в {args.xplane} нет CIFP {airport}")
        return loaded
    if args.cifp:
        cifp = Path(args.cifp)
        if cifp.is_dir():
            cifp = cifp / f"{airport}.dat"
        if not cifp.is_file():
            raise ValueError(f"нет файла {cifp}")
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
