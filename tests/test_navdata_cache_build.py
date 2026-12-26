"""Сборка navdata.sqlite: без DELETE на первой записи ICAO, перекрытие apt.dat, прогресс."""
import sqlite3
import time
from pathlib import Path

import pytest

from ru_atc.navdata import cache as cache_mod
from ru_atc.navdata.cache import _store_airport, build_cache, connect, ensure_cache
from ru_atc.navdata.parse_apt import parse_apt_text
from ru_atc.navdata.sources import collect_sources
from tests.test_navdata import FIX_HEADER, NAV_HEADER, cifp_line, write_mini_xplane

APT_CHILD_TABLES = (
    "runways", "frequencies", "taxi_nodes", "taxi_edges", "taxi_zones", "ramp_starts",
)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _synth_apt(count: int, prefix: str = "X") -> str:
    """Несколько тысяч аэродромов с ВПП, частотой, графом руления и стоянкой."""
    lines = [
        "I",
        "1200 Version - data cycle 2413, build 20241123, metadata AptXP1200.",
        "",
    ]
    for index in range(count):
        icao = f"{prefix}{index:04d}"
        lat = 10.0 + (index % 80) * 0.01
        lon = 20.0 + (index // 80) * 0.01
        lines.extend((
            f"1 100 0 0 {icao} Field {index}",
            f"1302 icao_id {icao}",
            (
                f"100 30.00 1 0 0.25 1 2 1 09 {lat:.8f} {lon:.8f} 0 0 3 0 0 0 "
                f"27 {lat:.8f} {lon + 0.02:.8f} 0 0 3 0 0 0"
            ),
            "1054 118000 TWR",
            f"1201 {lat:.8f} {lon:.8f} both 0 N0",
            f"1201 {lat + 0.001:.8f} {lon:.8f} junc 1 N1",
            "1202 0 1 twoway taxiway A",
            "1204 arrival 09",
            f"1300 {lat:.8f} {lon + 0.001:.8f} 90.00 gate jets STAND{index}",
        ))
    lines.append("99")
    return "\n".join(lines) + "\n"


def _only_global_airports(root: Path) -> None:
    _write(root / "Custom Scenery" / "scenery_packs.ini", """I
1000 Version
SCENERY_PACK Global Scenery/Global Airports/
""")


def _airport_child_deletes(sql: str) -> bool:
    text = " ".join(sql.split()).upper()
    return any(text.startswith(f"DELETE FROM {table.upper()}") for table in APT_CHILD_TABLES)


def test_store_airport_two_args_still_replaces_rows(tmp_path):
    """Прямой вызов с двумя аргументами по-прежнему стирает прежние ряды ICAO."""
    first = parse_apt_text("""
1 10 0 0 UUEE Sheremetyevo
1302 icao_id UUEE
1054 118100 TWR
1201 55.10000000 37.10000000 both 0 FROM_FIRST
1300 55.10000000 37.10000000 1.00 gate all FROM_FIRST
""")[0]
    second = parse_apt_text("""
1 10 0 0 UUEE Sheremetyevo
1302 icao_id UUEE
1054 131500 TWR
""")[0]
    db = connect(tmp_path / "store.sqlite")
    db.executescript(
        """
        CREATE TABLE airports (
          icao TEXT PRIMARY KEY, name TEXT, lat REAL, lon REAL, elev_ft REAL,
          transition_alt_ft INTEGER, source TEXT
        );
        CREATE TABLE runways (
          airport TEXT, ident TEXT, lat REAL, lon REAL, heading_true REAL,
          length_m REAL, opposite TEXT
        );
        CREATE TABLE frequencies (
          airport TEXT, kind TEXT, mhz REAL, name TEXT, source TEXT
        );
        CREATE TABLE taxi_nodes (
          airport TEXT, node_id INTEGER, lat REAL, lon REAL, usage TEXT, name TEXT
        );
        CREATE TABLE taxi_edges (
          airport TEXT, edge_id INTEGER, start_id INTEGER, end_id INTEGER,
          oneway INTEGER, kind TEXT, width TEXT, name TEXT
        );
        CREATE TABLE taxi_zones (
          airport TEXT, edge_id INTEGER, kind TEXT, runways TEXT
        );
        CREATE TABLE ramp_starts (
          airport TEXT, seq INTEGER, lat REAL, lon REAL, heading REAL,
          ramp_type TEXT, equipment TEXT, name TEXT, width TEXT,
          operations TEXT, airlines TEXT
        );
        """
    )
    _store_airport(db, first)
    _store_airport(db, second)
    freqs = list(db.execute("SELECT mhz FROM frequencies WHERE airport='UUEE'"))
    assert len(freqs) == 1 and freqs[0]["mhz"] == pytest.approx(131.5)
    for table in APT_CHILD_TABLES:
        if table == "frequencies":
            continue
        assert db.execute(
            f"SELECT COUNT(*) AS n FROM {table} WHERE airport='UUEE'").fetchone()["n"] == 0
    db.close()


def test_build_cache_skips_delete_on_first_airports(tmp_path):
    write_mini_xplane(tmp_path)
    _only_global_airports(tmp_path)
    sources = collect_sources(tmp_path)
    db = connect(tmp_path / "nav.sqlite")
    seen = []
    db.set_trace_callback(seen.append)
    build_cache(db, sources)
    deletes = [sql for sql in seen if _airport_child_deletes(sql)]
    assert deletes == []
    assert db.execute("SELECT COUNT(*) AS n FROM airports").fetchone()["n"] == 4
    db.close()


def test_build_cache_thousands_of_airports_stays_fast(tmp_path):
    write_mini_xplane(tmp_path)
    _only_global_airports(tmp_path)
    _write(
        tmp_path / "Global Scenery" / "Global Airports" / "Earth nav data" / "apt.dat",
        _synth_apt(2000),
    )
    started = time.perf_counter()
    cache, rebuilt, _sources = ensure_cache(tmp_path, tmp_path / "cache" / "nav.sqlite")
    elapsed = time.perf_counter() - started
    assert rebuilt
    assert cache.db.execute("SELECT COUNT(*) AS n FROM airports").fetchone()["n"] == 2000
    assert cache.db.execute("SELECT COUNT(*) AS n FROM taxi_nodes").fetchone()["n"] == 4000
    assert cache.db.execute("SELECT COUNT(*) AS n FROM ramp_starts").fetchone()["n"] == 2000
    cache.close()
    assert elapsed < 2.0, f"сборка 2000 аэродромов заняла {elapsed:.2f} с"


def test_overlay_replaces_runways_frequencies_taxi_and_ramps(tmp_path):
    """Пакет выше Global Airports заменяет запись целиком, в том числе пустым графом."""
    write_mini_xplane(tmp_path)
    _write(tmp_path / "Custom Scenery" / "Empty ULLI" / "Earth nav data" / "apt.dat", """I
1200 Version - data cycle 2413, build 20241123, metadata AptXP1200.

1 79 0 0 ULLI Pulkovo
1302 icao_id ULLI
100 45.00 2 0 0.25 1 2 1 10L 59.11111111 30.11111111 0.00 0.00 3 0 1 1 28R 59.22222222 30.22222222 0.00 0.00 3 0 1 1
1054 119900 TWR OVER
99
""")
    _write(tmp_path / "Custom Scenery" / "scenery_packs.ini", """I
1000 Version
SCENERY_PACK Custom Scenery/Empty ULLI/
SCENERY_PACK Custom Scenery/Override UUEE/
SCENERY_PACK Global Scenery/Global Airports/
""")
    cache, rebuilt, _sources = ensure_cache(tmp_path, tmp_path / "nav.sqlite")
    assert rebuilt

    uuee_nodes = [row["name"] for row in cache.db.execute(
        "SELECT name FROM taxi_nodes WHERE airport='UUEE' ORDER BY rowid")]
    assert "FROM_GLOBAL" not in uuee_nodes
    assert "06C/24C_stop" in uuee_nodes
    assert cache.frequencies("UUEE")["tower"][0][0] == pytest.approx(131.5)
    assert cache.frequencies("UUEE")["delivery"][0][0] == pytest.approx(120.9)
    assert "ground" not in cache.frequencies("UUEE")
    uuee_stands = [row["name"] for row in cache.db.execute(
        "SELECT name FROM ramp_starts WHERE airport='UUEE'")]
    assert "FROM_GLOBAL" not in uuee_stands
    assert set(uuee_stands) == {"1", "12"}
    assert cache.db.execute(
        "SELECT COUNT(*) AS n FROM taxi_edges WHERE airport='UUEE'").fetchone()["n"] == 2
    assert cache.db.execute(
        "SELECT COUNT(*) AS n FROM taxi_zones WHERE airport='UUEE'").fetchone()["n"] >= 1

    ulli = cache.taxi_network("ULLI")
    assert ulli is not None
    assert ulli.nodes == {} and ulli.edges == [] and ulli.stands == []
    assert cache.db.execute(
        "SELECT COUNT(*) AS n FROM taxi_nodes WHERE airport='ULLI'").fetchone()["n"] == 0
    assert cache.db.execute(
        "SELECT COUNT(*) AS n FROM taxi_edges WHERE airport='ULLI'").fetchone()["n"] == 0
    assert cache.db.execute(
        "SELECT COUNT(*) AS n FROM taxi_zones WHERE airport='ULLI'").fetchone()["n"] == 0
    assert cache.db.execute(
        "SELECT COUNT(*) AS n FROM ramp_starts WHERE airport='ULLI'").fetchone()["n"] == 0
    runways = {row["ident"]: row for row in cache.runways("ULLI")}
    assert set(runways) == {"10L", "28R"}
    assert runways["10L"]["lat"] == pytest.approx(59.11111111)
    assert cache.frequencies("ULLI")["tower"][0][0] == pytest.approx(119.9)
    cache.close()


def test_duplicate_icao_in_same_apt_file_replaces_previous_rows(tmp_path):
    write_mini_xplane(tmp_path)
    _only_global_airports(tmp_path)
    _write(tmp_path / "Global Scenery" / "Global Airports" / "Earth nav data" / "apt.dat", """I
1200 Version - data cycle 2413, build 20241123, metadata AptXP1200.

1 10 0 0 UUEE First
1302 icao_id UUEE
100 30.00 1 0 0.25 1 2 1 06 55.10000000 37.10000000 0 0 3 0 0 0 24 55.10000000 37.12000000 0 0 3 0 0 0
1054 118100 TWR
1201 55.10000000 37.10000000 both 0 FIRST
1201 55.10100000 37.10000000 junc 1 FIRST2
1202 0 1 twoway taxiway A
1204 arrival 06
1300 55.10000000 37.10000000 1.00 gate all FIRST

1 10 0 0 UUEE Second
1302 icao_id UUEE
1054 131500 TWR
99
""")
    cache, _, _ = ensure_cache(tmp_path, tmp_path / "nav.sqlite")
    net = cache.taxi_network("UUEE")
    assert net is not None
    assert net.nodes == {} and net.edges == [] and net.stands == []
    assert cache.frequencies("UUEE")["tower"][0][0] == pytest.approx(131.5)
    assert cache.runways("UUEE") == []
    for table in APT_CHILD_TABLES:
        if table == "frequencies":
            continue
        assert cache.db.execute(
            f"SELECT COUNT(*) AS n FROM {table} WHERE airport='UUEE'").fetchone()["n"] == 0
    cache.close()


def test_apt_dat_progress_updates_inside_large_file(tmp_path):
    write_mini_xplane(tmp_path)
    _only_global_airports(tmp_path)
    _write(
        tmp_path / "Global Scenery" / "Global Airports" / "Earth nav data" / "apt.dat",
        _synth_apt(2500),
    )
    progress = []
    cache, rebuilt, _sources = ensure_cache(
        tmp_path, tmp_path / "nav.sqlite",
        progress=lambda message, fraction: progress.append((message, fraction)),
    )
    assert rebuilt
    cache.close()
    mid = [(message, fraction) for message, fraction in progress
           if message.startswith("Читаю аэродромы apt.dat: ")]
    assert [message for message, _fraction in mid] == [
        "Читаю аэродромы apt.dat: 1000", "Читаю аэродромы apt.dat: 2000"]
    assert all(0.80 <= fraction <= 0.91 for _message, fraction in mid)
    assert mid[0][1] <= mid[1][1]
    apt_fracs = [fraction for message, fraction in progress
                 if message.startswith("Читаю аэродромы apt.dat") or message.startswith("apt.dat ")]
    assert apt_fracs == sorted(apt_fracs)
    assert all(0.80 <= fraction <= 0.91 for fraction in apt_fracs)


def test_faa_cifp_replaces_airport_procedures(tmp_path):
    write_mini_xplane(tmp_path)
    _write(tmp_path / "Custom Data" / "FAACIFP18",
           cifp_line("UUEE", "NEWW1A", "sid", "RW24C", 10, "KUSIP") + "\n")
    cache, _, _ = ensure_cache(tmp_path, tmp_path / "nav.sqlite")
    rows = list(cache.db.execute(
        "SELECT ident, source FROM procedures WHERE airport='UUEE'"))
    assert [(row["ident"], row["source"]) for row in rows] == [("NEWW1A", "faa")]
    cache.close()


def test_atc_pack_replaces_same_facility_role(tmp_path):
    write_mini_xplane(tmp_path)
    pack = tmp_path / "Custom Scenery" / "Override UUEE" / "Earth nav data"
    _write(pack / "atc.dat", """A
1000
ATCFILE

CONTROLLER
NAME SHEREMETYEVO
FACILITY_ID UUEE
ROLE twr
ICAO UUEE
FREQ 11850
CONTROLLER_END
""")
    cache, _, _ = ensure_cache(tmp_path, tmp_path / "nav.sqlite")
    rows = list(cache.db.execute(
        "SELECT freq, source FROM controllers WHERE facility_id='UUEE' AND role='twr'"))
    assert len(rows) == 1
    assert rows[0]["freq"] == pytest.approx(118.5)
    cache.close()


def _index_names(db) -> set[str]:
    return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}


def test_repeat_icao_creates_airport_indexes_before_delete(tmp_path, monkeypatch):
    """Повтор ICAO (тот же файл или Custom Scenery) стирает ряды уже по индексу airport."""
    write_mini_xplane(tmp_path)
    seen_replace = []
    real_store = cache_mod._store_airport

    def wrapped(db, apt, replace=True):
        if replace:
            names = _index_names(db)
            seen_replace.append(names)
            needed = {"ix_rwy", "ix_freq", "ix_taxi_node", "ix_taxi_edge", "ix_taxi_zone", "ix_ramp"}
            assert needed <= names
            for table, index in (
                    ("runways", "ix_rwy"), ("frequencies", "ix_freq"),
                    ("taxi_nodes", "ix_taxi_node"), ("taxi_edges", "ix_taxi_edge"),
                    ("taxi_zones", "ix_taxi_zone"), ("ramp_starts", "ix_ramp")):
                plan = " ".join(
                    str(col) for row in db.execute(
                        f"EXPLAIN QUERY PLAN DELETE FROM {table} WHERE airport=?",
                        (apt.icao,))
                    for col in row)
                assert index in plan
                assert "SCAN" not in plan.upper()
        return real_store(db, apt, replace=replace)

    monkeypatch.setattr(cache_mod, "_store_airport", wrapped)
    cache, rebuilt, _sources = ensure_cache(tmp_path, tmp_path / "nav.sqlite")
    assert rebuilt
    assert seen_replace
    cache.close()


def test_duplicate_icao_in_same_file_indexes_before_delete(tmp_path, monkeypatch):
    write_mini_xplane(tmp_path)
    _only_global_airports(tmp_path)
    _write(tmp_path / "Global Scenery" / "Global Airports" / "Earth nav data" / "apt.dat", """I
1200 Version - data cycle 2413, build 20241123, metadata AptXP1200.

1 10 0 0 UUEE First
1302 icao_id UUEE
1054 118100 TWR
1201 55.10000000 37.10000000 both 0 FIRST

1 10 0 0 UUEE Second
1302 icao_id UUEE
1054 131500 TWR
99
""")
    seen_replace = []
    real_store = cache_mod._store_airport

    def wrapped(db, apt, replace=True):
        if replace:
            names = _index_names(db)
            seen_replace.append((apt.icao, names))
            assert {"ix_rwy", "ix_freq", "ix_taxi_node", "ix_taxi_edge",
                    "ix_taxi_zone", "ix_ramp"} <= names
        return real_store(db, apt, replace=replace)

    monkeypatch.setattr(cache_mod, "_store_airport", wrapped)
    cache, _, _ = ensure_cache(tmp_path, tmp_path / "nav.sqlite")
    assert [icao for icao, _names in seen_replace] == ["UUEE"]
    cache.close()


def test_empty_apt_dat_progress_has_no_division_by_zero(tmp_path):
    write_mini_xplane(tmp_path)
    _only_global_airports(tmp_path)
    _write(
        tmp_path / "Global Scenery" / "Global Airports" / "Earth nav data" / "apt.dat",
        "I\n1200 Version - data cycle 2413, build 20241123, metadata AptXP1200.\n\n99\n",
    )
    progress = []
    cache, rebuilt, _sources = ensure_cache(
        tmp_path, tmp_path / "nav.sqlite",
        progress=lambda message, fraction: progress.append((message, fraction)),
    )
    assert rebuilt
    cache.close()
    apt_fracs = [fraction for message, fraction in progress
                 if "apt.dat" in message or message.startswith("Читаю аэродромы")]
    assert apt_fracs
    assert all(0.80 <= fraction <= 0.91 for fraction in apt_fracs)
    assert apt_fracs == sorted(apt_fracs)
    assert progress[-1] == ("Кэш собран", 1.0)


def test_many_apt_files_progress_stays_monotonic(tmp_path):
    write_mini_xplane(tmp_path)
    packs = []
    for index in range(5):
        name = f"Pack {index}"
        packs.append(name)
        _write(tmp_path / "Custom Scenery" / name / "Earth nav data" / "apt.dat", f"""I
1200 Version - data cycle 2413, build 20241123, metadata AptXP1200.

1 10 0 0 ZZ{index:02d} Pack {index}
1302 icao_id ZZ{index:02d}
1054 118000 TWR
99
""")
    lines = ["I", "1000 Version"]
    for name in reversed(packs):
        lines.append(f"SCENERY_PACK Custom Scenery/{name}/")
    lines.append("SCENERY_PACK Global Scenery/Global Airports/")
    _write(tmp_path / "Custom Scenery" / "scenery_packs.ini", "\n".join(lines) + "\n")
    progress = []
    cache, rebuilt, _sources = ensure_cache(
        tmp_path, tmp_path / "nav.sqlite",
        progress=lambda message, fraction: progress.append((message, fraction)),
    )
    assert rebuilt
    cache.close()
    apt_fracs = [fraction for message, fraction in progress
                 if message.startswith("Читаю аэродромы apt.dat") or message.startswith("apt.dat ")]
    assert apt_fracs
    assert apt_fracs == sorted(apt_fracs)
    assert all(0.80 <= fraction <= 0.91 for fraction in apt_fracs)
    assert apt_fracs[-1] == pytest.approx(0.91)


def test_faa_cifp_delete_chunks_over_sqlite_variable_limit(tmp_path, monkeypatch):
    """FAACIFP18 легко содержит больше 999 аэродромов; старый SQLite даёт только 999 переменных."""
    write_mini_xplane(tmp_path)
    lines = [cifp_line("UUEE", "NEWW1A", "sid", "RW24C", 10, "KUSIP")]
    for index in range(1100):
        lines.append(cifp_line(f"{index:04d}", "TEST1A", "sid", "RW01", 10, "KUSIP"))
    _write(tmp_path / "Custom Data" / "FAACIFP18", "\n".join(lines) + "\n")

    real_connect = cache_mod.connect

    def limited(path):
        db = real_connect(path)
        if hasattr(db, "setlimit"):
            db.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
        return db

    monkeypatch.setattr(cache_mod, "connect", limited)
    cache, rebuilt, _sources = ensure_cache(tmp_path, tmp_path / "nav.sqlite")
    assert rebuilt
    uuee = list(cache.db.execute(
        "SELECT ident, source FROM procedures WHERE airport='UUEE'"))
    assert [(row["ident"], row["source"]) for row in uuee] == [("NEWW1A", "faa")]
    assert cache.db.execute(
        "SELECT COUNT(DISTINCT airport) AS n FROM procedures WHERE source='faa'"
    ).fetchone()["n"] == 1101
    ulli = list(cache.db.execute(
        "SELECT ident, source FROM procedures WHERE airport='ULLI'"))
    assert [(row["ident"], row["source"]) for row in ulli] == [("BEMA2E", "cifp")]
    cache.close()


def test_user_nav_and_user_fix_overlay_replace_matching_keys(tmp_path):
    write_mini_xplane(tmp_path)
    _write(tmp_path / "Custom Data" / "user_nav.dat", f"""I
{NAV_HEADER}

 3  55.97100000  37.50100000  600  11370  130  10.000  SVO   ENRT UU USER SVO
 3  10.00000000  20.00000000  0    11500  50   0.000  USR   ENRT UU USER ONLY
99
""")
    _write(tmp_path / "Custom Data" / "user_fix.dat", f"""I
{FIX_HEADER}

 57.90100000   34.00100000  KUSIP ENRT UU USER KUSIP
 10.00000000   20.00000000  UFIX1 ENRT UU USER FIX
99
""")
    cache, _, _ = ensure_cache(tmp_path, tmp_path / "nav.sqlite")
    svo = list(cache.db.execute(
        "SELECT lat, lon, name, source FROM navaids WHERE ident='SVO' AND region='UU' AND code=3"))
    assert len(svo) == 1
    assert svo[0]["name"] == "USER SVO" and svo[0]["source"] == "user"
    assert svo[0]["lat"] == pytest.approx(55.971)
    usr = list(cache.db.execute("SELECT source FROM navaids WHERE ident='USR'"))
    assert len(usr) == 1 and usr[0]["source"] == "user"
    kusip = list(cache.db.execute(
        "SELECT lat, name, source FROM fixes WHERE ident='KUSIP' AND region='UU' AND airport='ENRT'"))
    assert len(kusip) == 1
    assert kusip[0]["name"] == "USER KUSIP" and kusip[0]["source"] == "user"
    ufix = list(cache.db.execute("SELECT source FROM fixes WHERE ident='UFIX1'"))
    assert len(ufix) == 1 and ufix[0]["source"] == "user"
    cache.close()


def test_user_nav_and_user_fix_duplicate_keys_keep_last_row(tmp_path):
    write_mini_xplane(tmp_path)
    _write(tmp_path / "Custom Data" / "user_nav.dat", f"""I
{NAV_HEADER}

 3  55.97100000  37.50100000  600  11370  130  10.000  SVO   ENRT UU FIRST USER
 3  55.97200000  37.50200000  600  11370  130  10.000  SVO   ENRT UU SECOND USER
99
""")
    _write(tmp_path / "Custom Data" / "user_fix.dat", f"""I
{FIX_HEADER}

 57.90100000   34.00100000  KUSIP ENRT UU FIRST FIX
 57.90200000   34.00200000  KUSIP ENRT UU SECOND FIX
99
""")
    cache, _, _ = ensure_cache(tmp_path, tmp_path / "nav.sqlite")
    svo = list(cache.db.execute(
        "SELECT lat, name, source FROM navaids WHERE ident='SVO' AND region='UU' AND code=3"))
    assert len(svo) == 1
    assert svo[0]["name"] == "SECOND USER" and svo[0]["lat"] == pytest.approx(55.972)
    kusip = list(cache.db.execute(
        "SELECT lat, name FROM fixes WHERE ident='KUSIP' AND region='UU' AND airport='ENRT'"))
    assert len(kusip) == 1
    assert kusip[0]["name"] == "SECOND FIX" and kusip[0]["lat"] == pytest.approx(57.902)
    cache.close()


def test_empty_user_nav_and_user_fix_do_not_fail(tmp_path):
    write_mini_xplane(tmp_path)
    _write(tmp_path / "Custom Data" / "user_nav.dat", f"I\n{NAV_HEADER}\n\n99\n")
    _write(tmp_path / "Custom Data" / "user_fix.dat", f"I\n{FIX_HEADER}\n\n99\n")
    cache, rebuilt, _sources = ensure_cache(tmp_path, tmp_path / "nav.sqlite")
    assert rebuilt
    svo = list(cache.db.execute("SELECT source FROM navaids WHERE ident='SVO'"))
    assert len(svo) == 1 and svo[0]["source"] != "user"
    cache.close()

