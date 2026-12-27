"""Какой голос реально говорит за орган и какого он пола.

Silero v4_ru: baya, kseniya, xenia — женские; aidar, eugene — мужские.
Для edge-tts пол берётся из имени голоса (Dmitry / Svetlana).
pyttsx3 — один системный голос на всех: пол по имени SAPI (Irina, Zira, Elena, Anna —
женские; Pavel, David, Maxim — мужские), если имя не выдаёт пол — мужской.
"""
from __future__ import annotations

from typing import Optional

# Подстроки в нижнем регистре. «ksenia» — частая запись «kseniya».
_FEMALE = (
    "baya", "kseniya", "ksenia", "xenia", "irina", "svetlana",
    "zira", "elena", "anna",
)
_MALE = ("aidar", "eugene", "dmitry", "dmitri", "pavel", "david", "maxim")


def voice_gender(voice: Optional[str]) -> str:
    """'female' или 'male'. Незнакомое и пустое имя — мужской."""
    v = (voice or "").strip().lower().replace("ё", "е")
    if any(name in v for name in _FEMALE):
        return "female"
    if any(name in v for name in _MALE):
        return "male"
    return "male"


def speaking_voice(
    voice_cfg: Optional[dict],
    unit_type: str,
    engine: Optional[str] = None,
    voice_name: Optional[str] = None,
) -> str:
    """Имя голоса, которым этот орган говорит (или 'male', если выбрать не из чего)."""
    cfg = voice_cfg or {}
    eng = (engine if engine is not None else cfg.get("tts_engine") or "silero")
    eng = str(eng).strip().lower()
    if eng == "edge":
        return str(cfg.get("edge_voice") or "ru-RU-DmitryNeural")
    if eng == "pyttsx3":
        actual = (voice_name or "").strip()
        if actual:
            return actual
        return str(cfg.get("pyttsx3_voice") or "male")
    mapped = (cfg.get("unit_voices") or {}).get(unit_type)
    if mapped:
        return str(mapped)
    return str(cfg.get("silero_speaker") or "aidar")


def controller_gender(
    voice_cfg: Optional[dict],
    unit_type: str,
    engine: Optional[str] = None,
    voice_name: Optional[str] = None,
    sapi_gender: Optional[str] = None,
) -> str:
    eng = engine
    if eng is None:
        eng = (voice_cfg or {}).get("tts_engine") or "silero"
    eng = str(eng).strip().lower()
    if eng == "pyttsx3":
        meta = str(sapi_gender or "").strip().lower()
        if meta in ("female", "male"):
            return meta
        if voice_name:
            return voice_gender(voice_name)
    return voice_gender(speaking_voice(voice_cfg, unit_type, engine, voice_name=voice_name))


def controller_gender_for_tts(voice_cfg: Optional[dict], unit_type: str, tts=None) -> str:
    """Пол портрета по фактически загруженному движку. ``tts is None`` — только конфиг."""
    engine = getattr(tts, "name", None) if tts is not None else None
    voice_name = None
    sapi_gender = None
    if engine == "pyttsx3":
        voice_name = getattr(tts, "voice_name", None)
        sapi_gender = getattr(tts, "voice_gender", None)
    return controller_gender(
        voice_cfg, unit_type, engine, voice_name=voice_name, sapi_gender=sapi_gender,
    )
