"""Справочник авиакомпаний, позывных и ливрей CSL.

Файл ``data/traffic/airlines.yaml`` покрывает перевозчиков UUEE, UUDD,
UUWW и ULLI. Позывной совпадает с русской фразеологией. Ливрея
подбирается по пакетам Bluebell / X-CSL из статуса плагина (#22);
если своей раскраски нет или пакетов нет, возвращается запасной
вариант без ливреи — поле на провод не кладётся, пустую строку
схема протокола не принимает.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from ..config import resolve_path
from ..phraseology.callsign import DEFAULT_AIRLINES

BASE_AIRPORTS = ("UUEE", "UUDD", "UUWW", "ULLI")
REQUIRED_AIRLINES = (
    "AFL", "SDM", "SBI", "PBD", "SVR", "UTA", "NWS", "AZO", "RWZ",
    "AUL", "LLM", "AZV", "TYA", "KAR", "RLU", "SYL", "GZP", "ABG",
    "SHU", "IAE", "DRU", "SSF", "IZA", "UVT",
    "THY", "UAE", "FDB", "QTR", "ASL", "BRU", "UZB", "AHY",
    "CCA", "CSN", "CES", "ETD", "PGT",
)
# Все типы из airlines.yaml есть в performance.yaml. Кортеж оставлен
# для тестов: неизвестный CSL по-прежнему берёт запасной конверт A320.
KNOWN_TYPES_WITHOUT_PERFORMANCE: tuple[str, ...] = ()


def is_russian_carrier(code: str) -> bool:
    """Российский перевозчик: код есть в таблице радиопозывных фразеологии."""
    key = str(code or "").strip().upper()
    return key in DEFAULT_AIRLINES
_ICAO_OK = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
_AIRLINE_FIELDS = (
    "iata", "name", "spoken", "aliases", "types", "hubs", "airports", "liveries",
)
_LIVERY_FAMILIES = ("bluebell", "xcsl")
_LIVERY_TOKEN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_IATA = re.compile(r"^[A-Z0-9]{2}$")
_CSL_LINE = re.compile(
    r"^(?:AIRLINE|LIVERY|MATCHES|ICAO)\s+(\S+)(?:\s+(\S+))?(?:\s+(\S+))?\s*$",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class AirportShare:
    """Присутствие компании в аэропорту. Вес — для генератора рейсов."""

    icao: str
    hub: bool
    weight: float


@dataclass(frozen=True, slots=True)
class LiveryMap:
    """Коды оператора в пакете CSL и необязательная особая окраска."""

    operators: tuple[str, ...]
    special: str = ""


@dataclass(frozen=True, slots=True)
class Airline:
    icao: str
    iata: str
    name: str
    spoken: str
    aliases: tuple[str, ...]
    types: tuple[str, ...]
    hubs: tuple[str, ...]
    airports: tuple[AirportShare, ...]
    bluebell: LiveryMap
    xcsl: LiveryMap

    def serves(self, airport: str) -> bool:
        key = str(airport or "").strip().upper()
        return any(item.icao == key for item in self.airports)

    def share(self, airport: str) -> AirportShare | None:
        key = str(airport or "").strip().upper()
        for item in self.airports:
            if item.icao == key:
                return item
        return None

    def flies(self, icao_type: str) -> bool:
        return _type_code(icao_type) in self.types


@dataclass(frozen=True, slots=True)
class CslModel:
    """Одна строка сопоставления из ``xsb_aircraft.txt``."""

    icao_type: str
    operator: str = ""
    livery: str = ""


@dataclass(frozen=True, slots=True)
class LiveryMatch:
    """Что класть в spawn: код компании и необязательная особая ливрея.

    ``livery is None`` — запасной вариант «без ливреи»: поле не шлётся.
    XPMP2 тогда рисует тип без своей раскраски или статичную модель,
    если пакетов CSL нет.
    """

    airline: str
    icao_type: str
    family: str
    operator: str
    livery: str | None
    fallback: bool
    reason: str

    def spawn_fields(self) -> dict:
        """Поля ``airline`` и при наличии ``livery`` для кадра spawn."""
        fields = {}
        if self.airline:
            fields["airline"] = self.airline
        if self.livery:
            fields["livery"] = self.livery
        return fields


class AirlineCatalog:
    """Загруженный справочник. Поиск не бросает исключений на неизвестный код."""

    def __init__(self, airlines: dict[str, Airline]):
        self._airlines = dict(airlines)
        self._by_iata = {item.iata: item for item in self._airlines.values()}
        lookup: dict[str, str] = {}
        for item in self._airlines.values():
            for token in (item.icao, item.iata, item.name, item.spoken, *item.aliases):
                key = _alias_key(token)
                if key:
                    lookup.setdefault(key, item.icao)
        self._lookup = lookup

    def icaos(self) -> tuple[str, ...]:
        return tuple(sorted(self._airlines))

    def all(self) -> tuple[Airline, ...]:
        return tuple(self._airlines[code] for code in self.icaos())

    def get(self, code: str) -> Airline | None:
        """Компания по ICAO, IATA или алиасу. Нет такой — ``None``."""
        key = _alias_key(code)
        if not key:
            return None
        icao = self._lookup.get(key)
        if icao is None:
            return None
        return self._airlines[icao]

    def by_icao(self, code: str) -> Airline | None:
        key = str(code or "").strip().upper()
        return self._airlines.get(key)

    def by_iata(self, code: str) -> Airline | None:
        key = str(code or "").strip().upper()
        return self._by_iata.get(key)

    def for_airport(self, airport: str, *, hub_only: bool = False) -> tuple[Airline, ...]:
        key = str(airport or "").strip().upper()
        found = []
        for item in self.all():
            share = item.share(key)
            if share is None:
                continue
            if hub_only and not share.hub:
                continue
            found.append(item)
        found.sort(key=lambda item: (-(item.share(key).weight if item.share(key) else 0), item.icao))
        return tuple(found)

    def for_type(self, icao_type: str) -> tuple[Airline, ...]:
        try:
            kind = _type_code(icao_type)
        except ValueError:
            return ()
        return tuple(item for item in self.all() if kind in item.types)

    def spoken_table(self) -> dict[str, str]:
        """Код ICAO → радиопозывной, как ``DEFAULT_AIRLINES``."""
        return {item.icao: item.spoken for item in self.all()}

    def pick_livery(
        self,
        airline: str,
        icao_type: str = "",
        *,
        csl_names: list[str] | tuple[str, ...] | None = None,
        models: list[CslModel] | tuple[CslModel, ...] | None = None,
    ) -> LiveryMatch:
        """Подобрать ливрею. Любой сбой даёт запасной вариант, не исключение."""
        try:
            return _pick_livery(self, airline, icao_type, csl_names, models)
        except Exception:
            kind = ""
            try:
                kind = _type_code(icao_type) if icao_type else ""
            except ValueError:
                kind = str(icao_type or "").strip().upper()
            code = str(airline or "").strip().upper()
            return LiveryMatch(
                airline=code if _airline_token(code) else "",
                icao_type=kind,
                family="none",
                operator="",
                livery=None,
                fallback=True,
                reason="без ливреи",
            )


_CACHE: AirlineCatalog | None = None


def airlines_path() -> Path:
    return resolve_path("data/traffic/airlines.yaml")


def load_airlines(path: Path | str | None = None) -> AirlineCatalog:
    """Прочитать справочник. Без пути — файл по умолчанию, он кешируется."""
    global _CACHE
    if path is None:
        if _CACHE is None:
            _CACHE = read_airlines(airlines_path())
        return _CACHE
    return read_airlines(Path(path))


def read_airlines(path: Path) -> AirlineCatalog:
    """Разобрать YAML. Ошибка — ``ValueError`` по-русски, без половины справочника."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"справочник авиакомпаний не в UTF-8: {path}") from exc
    except OSError as exc:
        raise ValueError(f"справочник авиакомпаний не читается: {path}") from exc
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValueError(f"справочник авиакомпаний: неверный YAML ({path.name})") from exc
    if not isinstance(raw, dict):
        raise ValueError("справочник авиакомпаний: корень — объект YAML")
    unknown_root = set(raw) - {"airports", "airlines"}
    if unknown_root:
        raise ValueError(f"справочник авиакомпаний: неизвестное поле {sorted(unknown_root)[0]}")
    airports = raw.get("airports")
    if airports != list(BASE_AIRPORTS) and airports != BASE_AIRPORTS:
        if not isinstance(airports, list) or tuple(str(x).upper() for x in airports) != BASE_AIRPORTS:
            raise ValueError("справочник авиакомпаний: airports — UUEE, UUDD, UUWW, ULLI")
    table = raw.get("airlines")
    if not isinstance(table, dict) or not table:
        raise ValueError("справочник авиакомпаний: нужен непустой объект airlines")
    built: dict[str, Airline] = {}
    seen_iata: dict[str, str] = {}
    seen_alias: dict[str, str] = {}
    for key, item in table.items():
        airline = _airline(key, item)
        if airline.icao in built:
            raise ValueError(f"код ICAO {airline.icao} повторяется")
        if airline.iata in seen_iata:
            raise ValueError(f"код IATA {airline.iata} повторяется")
        seen_iata[airline.iata] = airline.icao
        for token in (airline.icao, airline.iata, airline.name, airline.spoken, *airline.aliases):
            alias = _alias_key(token)
            owner = seen_alias.get(alias)
            if owner and owner != airline.icao:
                raise ValueError(f"алиас {token!r} уже занят компанией {owner}")
            seen_alias[alias] = airline.icao
        expected = DEFAULT_AIRLINES.get(airline.icao)
        if expected and airline.spoken != expected:
            raise ValueError(
                f"{airline.icao}: позывной {airline.spoken!r} не совпадает с фразеологией ({expected})"
            )
        built[airline.icao] = airline
    missing_spoken = [code for code in DEFAULT_AIRLINES if code not in built]
    if missing_spoken:
        raise ValueError("в справочнике нет компании " + ", ".join(missing_spoken))
    missing = [code for code in REQUIRED_AIRLINES if code not in built]
    if missing:
        raise ValueError("в справочнике нет компании " + ", ".join(missing))
    covered = {share.icao for item in built.values() for share in item.airports}
    lost = [code for code in BASE_AIRPORTS if code not in covered]
    if lost:
        raise ValueError("в справочнике нет рейсов аэропорта " + ", ".join(lost))
    return AirlineCatalog(built)


def classify_csl_package(name: str) -> str:
    """Семейство пакета по имени папки из ``status.csl_names``."""
    text = str(name or "").strip()
    if not text:
        return "none"
    # Повтор имени пакета плагин помечает источником: ``BB_Airbus (livetraffic)``.
    text = re.sub(r"\s+\([^)]+\)\s*$", "", text).strip()
    if not text:
        return "none"
    upper = text.upper().replace(" ", "")
    if upper.startswith("BB_") or "BLUEBELL" in upper:
        return "bluebell"
    if "X-CSL" in text.upper() or "XCSL" in upper or upper.startswith("X_CSL"):
        return "xcsl"
    # X-CSL кладёт пакет типом ВС: A320, B738, SU95. В коде типа есть цифра.
    if re.fullmatch(r"[A-Z0-9]{2,4}", upper) and any(ch.isdigit() for ch in upper):
        return "xcsl"
    return "other"


def read_csl_models(path: Path | str) -> tuple[CslModel, ...]:
    """Прочитать ``xsb_aircraft.txt`` пакета. Битый файл — пустой список, без падения."""
    root = Path(path)
    index = root / "xsb_aircraft.txt" if root.is_dir() else root
    try:
        text = index.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ()
    found: list[CslModel] = []
    current_type = ""
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        match = _CSL_LINE.match(line)
        if not match:
            continue
        kind, operator, livery = match.group(1), match.group(2) or "", match.group(3) or ""
        try:
            icao_type = _type_code(kind)
        except ValueError:
            continue
        current_type = icao_type
        op = operator.strip().upper() if operator else ""
        liv = livery.strip() if livery else ""
        if op == "-" or (op and not _LIVERY_TOKEN.fullmatch(op)):
            op = ""
        if liv and not _LIVERY_TOKEN.fullmatch(liv):
            liv = ""
        found.append(CslModel(icao_type=current_type, operator=op, livery=liv))
    return tuple(found)


def _pick_livery(catalog, airline, icao_type, csl_names, models) -> LiveryMatch:
    kind = ""
    if icao_type:
        try:
            kind = _type_code(icao_type)
        except ValueError:
            kind = str(icao_type).strip().upper()
    found = catalog.get(airline) if airline else None
    code = found.icao if found is not None else str(airline or "").strip().upper()
    names = [str(item) for item in (csl_names or ()) if str(item).strip()]
    inventory = tuple(models or ())
    if not names and not inventory:
        return LiveryMatch(
            airline=found.icao if found else (code if _airline_token(code) else ""),
            icao_type=kind,
            family="none",
            operator="",
            livery=None,
            fallback=True,
            reason="без ливреи",
        )
    families = _family_order(names, inventory)
    family = families[0] if families else "none"
    if found is None:
        return LiveryMatch(
            airline=code if _airline_token(code) else "",
            icao_type=kind,
            family=family,
            operator="",
            livery=None,
            fallback=True,
            reason="без ливреи",
        )
    for family in families:
        mapping = _mapping_for(found, family)
        operators = mapping.operators
        if not operators:
            continue
        special = mapping.special if mapping.special and _LIVERY_TOKEN.fullmatch(mapping.special) else ""
        if inventory:
            chosen, special_hit = _match_inventory(inventory, kind, operators, special)
            if not chosen:
                continue
            special = special_hit
        else:
            chosen = operators[0]
        livery = special or None
        return LiveryMatch(
            airline=found.icao,
            icao_type=kind,
            family=family,
            operator=chosen,
            livery=livery,
            fallback=False,
            reason=family,
        )
    return LiveryMatch(
        airline=found.icao,
        icao_type=kind,
        family=families[0] if families else "none",
        operator="",
        livery=None,
        fallback=True,
        reason="без ливреи",
    )


def _match_inventory(models, icao_type, operators, special) -> tuple[str, str]:
    wanted = [item.upper() for item in operators]
    if icao_type:
        pool = [item for item in models if item.icao_type == icao_type]
    else:
        pool = list(models)
    if special:
        for item in pool:
            if item.operator in wanted and item.livery.upper() == special.upper():
                return item.operator, item.livery
    for operator in wanted:
        for item in pool:
            if item.operator == operator:
                return operator, ""
    return "", ""


def _mapping_for(found, family):
    if family == "xcsl":
        return found.xcsl
    if family == "bluebell":
        return found.bluebell
    return found.bluebell if found.bluebell.operators else found.xcsl


def _family_order(names, models) -> tuple[str, ...]:
    families = {classify_csl_package(name) for name in names}
    order = []
    if "bluebell" in families:
        order.append("bluebell")
    if "xcsl" in families:
        order.append("xcsl")
    if names and not order:
        order.append("other")
    elif not names and models:
        order.append("other")
    return tuple(order)


def _airline(key, item) -> Airline:
    code = _airline_code(key)
    if not isinstance(item, dict):
        raise ValueError(f"{code}: нужен объект")
    unknown = set(item) - set(_AIRLINE_FIELDS)
    if unknown:
        raise ValueError(f"{code}: неизвестное поле {sorted(unknown)[0]}")
    iata = str(item.get("iata") or "").strip().upper()
    if not _IATA.fullmatch(iata):
        raise ValueError(f"{code}: код IATA — 2 латинских буквы или цифры")
    name = item.get("name")
    spoken = item.get("spoken")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"{code}: нужно имя")
    if not isinstance(spoken, str) or not spoken.strip():
        raise ValueError(f"{code}: нужен непустой радиопозывной")
    aliases = _aliases(code, item.get("aliases"))
    types = _types(code, item.get("types"))
    airports, hubs = _airports(code, item.get("airports"), item.get("hubs"))
    liveries = item.get("liveries")
    if not isinstance(liveries, dict):
        raise ValueError(f"{code}: нужен объект liveries")
    unknown_liv = set(liveries) - set(_LIVERY_FAMILIES) - {"special"}
    if unknown_liv:
        raise ValueError(f"{code}: неизвестное поле liveries.{sorted(unknown_liv)[0]}")
    special = liveries.get("special") or ""
    if special and (not isinstance(special, str) or not _LIVERY_TOKEN.fullmatch(special)):
        raise ValueError(f"{code}: особая ливрея — латиница, цифры, _ или -")
    bluebell = _livery_map(code, "bluebell", liveries.get("bluebell"), special)
    xcsl = _livery_map(code, "xcsl", liveries.get("xcsl"), special)
    return Airline(
        icao=code,
        iata=iata,
        name=name.strip(),
        spoken=spoken.strip(),
        aliases=aliases,
        types=types,
        hubs=hubs,
        airports=airports,
        bluebell=bluebell,
        xcsl=xcsl,
    )


def _livery_map(code, family, raw, special) -> LiveryMap:
    if raw is None:
        operators: tuple[str, ...] = ()
    elif isinstance(raw, str):
        operators = (_operator(code, family, raw),) if raw.strip() else ()
    elif isinstance(raw, list):
        operators = tuple(_operator(code, family, item) for item in raw)
    else:
        raise ValueError(f"{code}: liveries.{family} — список кодов оператора")
    if len(set(operators)) != len(operators):
        raise ValueError(f"{code}: liveries.{family} повторяет код")
    return LiveryMap(operators=operators, special=str(special or ""))


def _operator(code, family, value) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{code}: liveries.{family} — пустой код")
    token = value.strip().upper()
    if not _LIVERY_TOKEN.fullmatch(token):
        raise ValueError(f"{code}: liveries.{family} код {value!r} не годится для CSL")
    return token


def _aliases(code, raw) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError(f"{code}: aliases — список")
    out = []
    seen = set()
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{code}: пустой алиас")
        key = _alias_key(item)
        if key in seen:
            continue
        seen.add(key)
        out.append(item.strip())
    return tuple(out)


def _types(code, raw) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"{code}: нужен непустой список types")
    out = []
    seen = set()
    for item in raw:
        kind = _type_code(item)
        if kind in seen:
            raise ValueError(f"{code}: тип {kind} повторяется")
        seen.add(kind)
        out.append(kind)
    return tuple(out)


def _airports(code, raw, hubs_raw) -> tuple[tuple[AirportShare, ...], tuple[str, ...]]:
    if not isinstance(raw, dict) or not raw:
        raise ValueError(f"{code}: нужен непустой объект airports")
    shares = []
    seen = set()
    for key, item in raw.items():
        airport = str(key or "").strip().upper()
        if airport not in BASE_AIRPORTS:
            raise ValueError(f"{code}: аэропорт {key!r} не из UUEE, UUDD, UUWW, ULLI")
        if airport in seen:
            raise ValueError(f"{code}: аэропорт {airport} повторяется")
        seen.add(airport)
        if not isinstance(item, dict):
            raise ValueError(f"{code}: {airport} — объект hub/weight")
        unknown = set(item) - {"hub", "weight"}
        if unknown:
            raise ValueError(f"{code}: {airport}: неизвестное поле {sorted(unknown)[0]}")
        hub = item.get("hub", False)
        if not isinstance(hub, bool):
            raise ValueError(f"{code}: {airport}: hub — да/нет")
        weight = item.get("weight")
        if isinstance(weight, bool) or not isinstance(weight, (int, float)):
            raise ValueError(f"{code}: {airport}: нужен вес")
        number = float(weight)
        if number != number or number <= 0:
            raise ValueError(f"{code}: {airport}: вес должен быть больше нуля")
        shares.append(AirportShare(icao=airport, hub=hub, weight=number))
    hubs = []
    if hubs_raw is None:
        hubs = [item.icao for item in shares if item.hub]
    else:
        if not isinstance(hubs_raw, list):
            raise ValueError(f"{code}: hubs — список")
        for item in hubs_raw:
            airport = str(item or "").strip().upper()
            if airport not in BASE_AIRPORTS:
                raise ValueError(f"{code}: хаб {item!r} не из четырёх аэропортов")
            if airport not in seen:
                raise ValueError(f"{code}: хаб {airport} нет в airports")
            share = next(s for s in shares if s.icao == airport)
            if not share.hub:
                raise ValueError(f"{code}: хаб {airport} должен быть hub: true")
            hubs.append(airport)
        marked = {item.icao for item in shares if item.hub}
        if set(hubs) != marked:
            raise ValueError(f"{code}: hubs и airports.hub расходятся")
    shares.sort(key=lambda item: BASE_AIRPORTS.index(item.icao))
    return tuple(shares), tuple(hubs)


def _airline_token(value: str) -> bool:
    return len(value) == 3 and all(ch in _ICAO_OK for ch in value)


def _airline_code(value) -> str:
    if not isinstance(value, str):
        raise ValueError("код авиакомпании ICAO — строка")
    key = value.strip().upper()
    if len(key) != 3 or any(ch not in _ICAO_OK for ch in key):
        raise ValueError(f"код авиакомпании ICAO {value!r}: 3 латинских буквы или цифры")
    return key


def _type_code(value) -> str:
    if not isinstance(value, str):
        raise ValueError("код типа ICAO — строка")
    key = value.strip().upper()
    if not 2 <= len(key) <= 4 or any(ch not in _ICAO_OK for ch in key):
        raise ValueError(f"код типа ICAO {value!r}: 2–4 латинских буквы или цифры")
    return key


def _alias_key(value) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().lower().replace("ё", "е"))
