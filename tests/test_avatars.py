"""Пол голоса диспетчера и наличие маленьких портретов."""
import struct
from pathlib import Path

import pytest
import yaml

from ru_atc.avatars import ASSETS, avatar_file
from ru_atc.voice.voices import (
    controller_gender,
    controller_gender_for_tts,
    speaking_voice,
    voice_gender,
)


def _png_size(path: Path):
    data = path.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    return struct.unpack(">II", data[16:24])


def test_avatar_pngs_are_small_icons():
    for gender in ("female", "male"):
        path = avatar_file(gender)
        assert path is not None and path.parent == ASSETS
        w, h = _png_size(path)
        assert 64 <= w <= 128 and 64 <= h <= 128
        assert path.stat().st_size < 80_000


def test_missing_avatar_is_none(tmp_path, monkeypatch):
    monkeypatch.setattr("ru_atc.avatars.ASSETS", tmp_path)
    assert avatar_file("female") is None
    assert avatar_file("male") is None
    assert avatar_file("other") is None


@pytest.mark.parametrize("voice,gender", [
    ("baya", "female"),
    ("kseniya", "female"),
    ("xenia", "female"),
    ("aidar", "male"),
    ("eugene", "male"),
    ("ru-RU-SvetlanaNeural", "female"),
    ("ru-RU-DmitryNeural", "male"),
    ("Microsoft Irina Desktop", "female"),
    ("Microsoft Zira Desktop", "female"),
    ("Microsoft Elena Desktop", "female"),
    ("Microsoft Anna Desktop", "female"),
    ("Microsoft Pavel Desktop", "male"),
    ("Microsoft David Desktop", "male"),
    ("Microsoft Maxim Desktop", "male"),
    ("", "male"),
    (None, "male"),
    ("unknown-voice", "male"),
])
def test_voice_gender(voice, gender):
    assert voice_gender(voice) == gender


def test_unit_voices_and_fallbacks():
    silero = {
        "tts_engine": "silero",
        "silero_speaker": "aidar",
        "unit_voices": {
            "delivery": "baya", "ground": "eugene", "tower": "xenia",
            "radar": "aidar", "approach": "kseniya", "control": "eugene",
        },
    }
    assert controller_gender(silero, "delivery") == "female"
    assert controller_gender(silero, "tower") == "female"
    assert controller_gender(silero, "approach") == "female"
    assert controller_gender(silero, "ground") == "male"
    assert controller_gender(silero, "control") == "male"
    assert speaking_voice(silero, "radar") == "aidar"
    # орган без своей записи — голос по умолчанию
    assert controller_gender(silero, "unknown") == "male"

    edge = {"tts_engine": "edge", "edge_voice": "ru-RU-SvetlanaNeural", "unit_voices": silero["unit_voices"]}
    assert controller_gender(edge, "ground") == "female"   # говорит Светлана, не eugene
    edge["edge_voice"] = "ru-RU-DmitryNeural"
    assert controller_gender(edge, "delivery") == "male"

    assert controller_gender({"tts_engine": "pyttsx3"}, "delivery") == "male"
    assert controller_gender({"tts_engine": "pyttsx3", "pyttsx3_voice": "Irina"}, "tower") == "female"


def test_avatar_gender_follows_fallback_sapi_voice_not_silero_units():
    """Silero в конфиге, реально говорит pyttsx3: пол — по голосу SAPI, не по unit_voices."""
    silero = {
        "tts_engine": "silero",
        "silero_speaker": "aidar",
        "unit_voices": {
            "delivery": "baya", "ground": "eugene", "tower": "xenia",
            "radar": "aidar", "approach": "kseniya", "control": "eugene",
        },
    }
    assert controller_gender(silero, "delivery") == "female"
    assert controller_gender(
        silero, "delivery", engine="pyttsx3", voice_name="Microsoft Irina Desktop",
    ) == "female"
    assert controller_gender(
        silero, "delivery", engine="pyttsx3", voice_name="Microsoft Pavel Desktop",
    ) == "male"
    assert controller_gender(
        silero, "ground", engine="pyttsx3", voice_name="Microsoft Zira Desktop",
    ) == "female"
    assert controller_gender(
        silero, "tower", engine="pyttsx3", sapi_gender="male",
    ) == "male"
    # Silero по-прежнему берёт unit_voices органа
    assert controller_gender(silero, "delivery", engine="silero") == "female"
    assert controller_gender(silero, "ground", engine="silero") == "male"


def test_avatar_gender_uses_live_engine_and_survives_missing_speaker():
    """Пол портрета — по фактическому TTS; без speaker/tts окно не падает."""
    silero = {
        "tts_engine": "silero",
        "silero_speaker": "aidar",
        "unit_voices": {
            "delivery": "aidar", "ground": "kseniya", "tower": "xenia",
            "radar": "aidar", "approach": "kseniya", "control": "eugene",
        },
    }

    class _Tts:
        def __init__(self, name, voice_name="", voice_gender=""):
            self.name = name
            self.voice_name = voice_name
            self.voice_gender = voice_gender

    assert controller_gender_for_tts(silero, "delivery", None) == "male"
    assert controller_gender_for_tts(silero, "ground", None) == "female"
    assert controller_gender_for_tts(silero, "delivery", _Tts("silero")) == "male"
    assert controller_gender_for_tts(silero, "ground", _Tts("silero")) == "female"
    irina = _Tts("pyttsx3", "Microsoft Irina Desktop", "female")
    pavel = _Tts("pyttsx3", "Microsoft Pavel Desktop", "male")
    assert controller_gender_for_tts(silero, "delivery", irina) == "female"
    assert controller_gender_for_tts(silero, "ground", pavel) == "male"
    edge = dict(silero, tts_engine="silero", edge_voice="ru-RU-SvetlanaNeural")
    assert controller_gender_for_tts(edge, "delivery", _Tts("edge")) == "female"
    none_tts = _Tts("none")
    assert controller_gender_for_tts(silero, "tower", none_tts) == "female"


def test_example_config_matches_voices_and_lenient_readback():
    root = Path(__file__).resolve().parents[1]
    raw = yaml.safe_load((root / "config.example.yaml").read_text(encoding="utf-8"))
    assert raw["atc"]["readback_strictness"] == "lenient"
    voice = raw["voice"]
    assert controller_gender(voice, "delivery") == "female"   # baya
    assert controller_gender(voice, "ground") == "male"       # eugene
    assert controller_gender(voice, "tower") == "female"      # xenia
    assert controller_gender(voice, "radar") == "male"        # aidar
    assert controller_gender(voice, "approach") == "male"
    assert controller_gender(voice, "control") == "male"
