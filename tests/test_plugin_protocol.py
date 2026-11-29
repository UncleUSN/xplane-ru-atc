"""Договор UDP плагина: схема, векторы, числа на странице вики."""
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[1]
PROTOCOL = ROOT / "plugin" / "protocol" / "v1"
WIKI = ROOT / "docs" / "wiki" / "Протокол-плагина.md"

SKIP_TABLE = {"description"}


def load(name):
    return json.loads((PROTOCOL / name).read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def constants():
    return load("constants.json")


@pytest.fixture(scope="module")
def schema():
    return load("envelope.schema.json")


@pytest.fixture(scope="module")
def examples():
    return load("examples.json")


@pytest.fixture(scope="module")
def validator(schema):
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def test_schema_limits_match_constants(schema, constants):
    defs = schema["$defs"]
    assert defs["version"]["const"] == constants["protocol"]
    assert defs["seq"]["minimum"] == 1
    assert defs["seq"]["maximum"] == constants["seq_modulus"] - 1
    assert defs["id"]["maxLength"] == constants["id_max_len"]
    assert defs["callsign"]["maxLength"] == constants["callsign_max_len"]
    assert defs["livery"]["maxLength"] == constants["livery_max_len"]
    assert defs["detail"]["maxLength"] == constants["detail_max_len"]
    assert defs["modeS"]["minimum"] == constants["mode_s_min"]
    assert defs["modeS"]["maximum"] == constants["mode_s_max"]
    assert defs["altFt"]["minimum"] == constants["alt_ft_min"]
    assert defs["altFt"]["maximum"] == constants["alt_ft_max"]
    assert defs["aircraftCount"]["maximum"] == constants["max_aircraft"]
    assert defs["idList"]["maxItems"] == constants["max_aircraft"]
    assert defs["errorList"]["maxItems"] == constants["max_errors_retained"]
    assert defs["errorCode"]["enum"] == constants["error_codes"]
    assert defs["batchCore"]["properties"]["msgs"]["maxItems"] == constants["max_batch_messages"]
    assert defs["statusCore"]["properties"]["csl"]["enum"] == constants["csl_values"]
    assert defs["statusCore"]["properties"]["tcas"]["enum"] == constants["tcas_values"]
    assert defs["statusCore"]["properties"]["link"]["enum"] == constants["link_values"]
    assert defs["helloCore"]["properties"]["app"]["const"] == constants["app_name"]
    assert defs["helloAckCore"]["properties"]["plugin"]["const"] == constants["plugin_name"]


def test_examples_match_schema(validator, examples, constants):
    ops = set(constants["brain_to_plugin"] + constants["plugin_to_brain"])
    seen = set()
    for case in examples["valid"]:
        errors = sorted(validator.iter_errors(case["message"]), key=lambda e: list(e.path))
        assert not errors, (case["name"], [e.message for e in errors])
        seen.add(case["message"]["op"])
        raw = json.dumps(case["message"], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        assert raw[:1] == b"{"
        assert b"\x00" not in raw
        assert len(raw) <= constants["max_packet_bytes"]
    assert seen == ops
    for case in examples["invalid"]:
        assert not validator.is_valid(case["message"]), case["name"]


def framing_error(payload: bytes, max_packet: int):
    """Шаги 1–4 раздела «Разбор датаграммы»."""
    if len(payload) > max_packet:
        return "too_large"
    if b"\x00" in payload:
        return "nul"
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        return "bad_utf8"
    try:
        value, end = json.JSONDecoder().raw_decode(text)
    except json.JSONDecodeError:
        return "bad_json"
    if text[end:].strip():
        return "bad_json"
    if not isinstance(value, dict):
        return "bad_json"
    return None


def test_framing_rules(examples, constants):
    limit = constants["max_packet_bytes"]
    good = json.dumps(examples["valid"][0]["message"], separators=(",", ":")).encode("utf-8")
    assert framing_error(good, limit) is None
    assert framing_error(good + b"\n", limit) is None
    assert framing_error(b"\xff", limit) == "bad_utf8"
    assert framing_error(b"\x00" + good, limit) == "nul"
    assert framing_error(b"{}", limit) is None
    assert framing_error(b"{", limit) == "bad_json"
    assert framing_error(good + good, limit) == "bad_json"
    assert framing_error(b"\xef\xbb\xbf" + good, limit) == "bad_json"
    assert framing_error(b"[]", limit) == "bad_json"
    assert framing_error(b" " * (limit + 1), limit) == "too_large"


def seq_accepts(last, new, modulus, window):
    if last is None:
        return True
    delta = (new - last) % modulus
    return 0 < delta < window


def test_seq_window_cases(constants):
    modulus = constants["seq_modulus"]
    window = constants["seq_window"]
    assert modulus == 2**32
    assert window == 2**31
    for case in constants["seq_cases"]:
        got = seq_accepts(case["last"], case["new"], modulus, window)
        assert got is case["accept"], case


def heading_delta(old, new):
    return (new - old + 540) % 360 - 180


def test_heading_takes_the_short_turn():
    assert heading_delta(10, 20) == 10
    assert heading_delta(350, 10) == 20
    assert heading_delta(10, 350) == -20


def _cell(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return value
    return format(value, "g") if isinstance(value, float) else str(value)


def _table(text):
    rows = {}
    for line in text.splitlines():
        parts = [part.strip() for part in line.strip().strip("|").split("|")]
        if len(parts) != 2 or not (parts[0].startswith("`") and parts[0].endswith("`")):
            continue
        rows[parts[0][1:-1]] = parts[1]
    return rows


def test_wiki_table_matches_constants(constants):
    text = WIKI.read_text(encoding="utf-8")
    summary = text.split("## Сводка чисел", 1)[1]
    rows = _table(summary)
    for key, value in constants.items():
        if key in SKIP_TABLE or isinstance(value, (dict, list)):
            continue
        assert rows[key] == _cell(value), key
    for key in rows:
        assert key in constants


def _json_fences(text):
    blocks = []
    lang = None
    buf = []
    inside = False
    for line in text.splitlines():
        if line.startswith("```"):
            if not inside:
                inside = True
                lang = line[3:].strip()
                buf = []
            else:
                if lang == "json":
                    blocks.append("\n".join(buf))
                inside = False
        elif inside:
            buf.append(line)
    return blocks


def test_wiki_examples_are_valid_datagrams(validator):
    blocks = _json_fences(WIKI.read_text(encoding="utf-8"))
    assert len(blocks) >= 8
    for block in blocks:
        message = json.loads(block)
        errors = list(validator.iter_errors(message))
        assert not errors, [e.message for e in errors]


def test_wiki_names_ops_codes_and_config(constants):
    text = WIKI.read_text(encoding="utf-8")
    for op in constants["brain_to_plugin"] + constants["plugin_to_brain"]:
        assert f"`{op}`" in text
    for code in constants["error_codes"]:
        assert f"`{code}`" in text
    for key in constants["config_keys"].values():
        assert key in text
    for value in constants["csl_values"] + constants["tcas_values"] + constants["link_values"]:
        assert f"`{value}`" in text
    assert "SetLocation" in text
    assert "UTF-8" in text
    assert "little-endian" in text
    side = (ROOT / "docs" / "wiki" / "_Sidebar.md").read_text(encoding="utf-8")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "[[Протокол плагина]]" in side
    assert "Протокол-плагина.md" in readme


def _batch(template, count, session):
    msgs = []
    for index in range(count):
        item = json.loads(json.dumps(template))
        item["id"] = f"a{index:02d}"
        msgs.append(item)
    return {
        "v": 1,
        "op": "batch",
        "seq": 1,
        "session": session,
        "msgs": msgs,
    }


def _bytes(message):
    return len(json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def test_full_traffic_frame_must_be_split(examples, constants):
    """19 полных update входят в 8192 байт, 63 полных — нет. Короткая поза на 63 входит."""
    by_name = {case["name"]: case["message"] for case in examples["valid"]}
    session = by_name["hello"]["session"]
    full = {key: value for key, value in by_name["update"].items()
            if key not in ("v", "seq", "session")}
    pose = {key: value for key, value in by_name["update_pose"].items()
            if key not in ("v", "seq", "session")}
    limit = constants["max_packet_bytes"]
    assert _bytes(_batch(full, 19, session)) <= limit
    assert _bytes(_batch(full, constants["max_aircraft"], session)) > limit
    assert _bytes(_batch(pose, constants["max_aircraft"], session)) <= limit
