"""Связка: источник данных -> автомат фаз/контроллер -> речь/UI."""
from __future__ import annotations

import argparse
import io
import logging
import os
import queue
import random
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from . import __version__
from .airspace import Airspace
from .config import load_config, prepare_runtime_caches, resolve_path
from .controller import Controller
from .events import Hint, PilotMessage, Transmission
from .phases import PHASE_RU
from .radio_bus import ROLE_AI, RadioBus, RadioTransmission

log = logging.getLogger("ru_atc")


class _NullWriter(io.TextIOBase):
    """Поток-заглушка для оконного exe, где ``sys.stdout`` / ``sys.stderr`` равны ``None``.

    Сторонние библиотеки (в том числе ``torch.hub``) пишут в stderr без проверки.
    Без ``write`` это падает с ``'NoneType' object has no attribute 'write'``.
    """

    encoding = "utf-8"
    errors = "replace"

    def write(self, s):  # noqa: ANN001
        if s is None:
            return 0
        try:
            return len(s)
        except TypeError:
            return 0

    def flush(self) -> None:
        return None

    def isatty(self) -> bool:
        return False

    def writable(self) -> bool:
        return True

    def readable(self) -> bool:
        return False

    def seekable(self) -> bool:
        return False

    def fileno(self) -> int:
        raise io.UnsupportedOperation("fileno")

    def writelines(self, lines) -> None:  # noqa: ANN001
        for line in lines:
            self.write(line)


def ensure_stdio() -> None:
    """Подставить безопасный поток, если оконный процесс оставил stdout/stderr пустыми."""
    if sys.stdout is None:
        try:
            sys.stdout = open(os.devnull, "w", encoding="utf-8")
        except OSError:
            sys.stdout = _NullWriter()
    if sys.stderr is None:
        try:
            sys.stderr = open(os.devnull, "w", encoding="utf-8")
        except OSError:
            sys.stderr = _NullWriter()


def setup_logging(log_dir: str, verbose: bool = False) -> Path:
    d = resolve_path(log_dir)
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"atc_{datetime.now():%Y%m%d_%H%M%S}.log"
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        handlers=[logging.FileHandler(path, encoding="utf-8")],
    )
    return path


def make_source(cfg, controller, airspace, demo: bool):
    sc = cfg["sim"]
    src = sc.get("source", "webapi")
    if src == "mock" or demo:
        from .sources.mock import MockFlight, MockSource
        fp = cfg["flight_plan"]
        flight = MockFlight(airspace.airports[fp["departure"]], airspace.airports[fp["arrival"]], controller)
        return MockSource(flight, float(sc.get("mock_time_scale", 4.0)))
    if src == "udp":
        from .sources.udp import UdpSource
        return UdpSource(sc.get("host", "127.0.0.1"), int(sc.get("udp_port", 49000)),
                         int(sc.get("udp_listen_port", 49010)), use_zibo=sc.get("use_zibo_datarefs", True))
    from .sources.webapi import WebApiSource
    return WebApiSource(sc.get("host", "localhost"), int(sc.get("webapi_port", 8086)),
                        sc.get("use_zibo_datarefs", True), sc.get("webapi_version", "auto"))


class App:
    def __init__(self, cfg: dict, demo: bool = False, no_voice: bool = False, traffic_poc: bool = False,
                 traffic_pattern: bool = False):
        self.cfg = cfg
        self.traffic_poc = traffic_poc
        self.traffic_pattern = traffic_pattern
        self.plugin_link = None
        self.scripted = None
        self.pattern = None
        self.live = None
        self.live_atc = None
        self._live_icao = ""
        self._live_atc_t: float | None = None
        self._live_failed = False
        self._live_plugin_session: str | None = None
        self._csl_warned = False
        self._tcas_notice: str | None = None
        self._version_notice: str | None = None
        self.airspace = Airspace.load(cfg["airports_file"], cfg["airspace_file"])
        self.ctl = Controller(cfg, self.airspace, random.Random())
        from .ai.sequence import RunwaySequencer
        self.sequencer = RunwaySequencer()
        self.ctl.attach_sequencer(self.sequencer)
        self.source = make_source(cfg, self.ctl, self.airspace, demo)
        self.radio = RadioBus(on_air=self._on_radio_air, on_enqueue=self._on_radio_enqueue)
        self.ai_voice = None
        self.ui_q: "queue.Queue" = queue.Queue()
        self.lock = threading.Lock()
        self.voice_on = cfg["voice"].get("enabled", True) and not no_voice
        self.speaker = None
        self.stt = None
        self.recorder = None
        self.ptt = None
        self.pilot_bot = None
        if demo:
            from .sources.mock import ScriptedPilot
            self.pilot_bot = ScriptedPilot(self.ctl, self.source.flight)
        # План полёта из FMC Zibo / .fms. В mock-режиме не используется (маршрут демо берётся из config.yaml)
        self.fp_provider = None
        if not demo and cfg["sim"].get("source") != "mock":
            from .flightplan import FlightPlanProvider
            prov = FlightPlanProvider(cfg, on_change=self._on_plan)
            if prov.mode not in ("config", "off", "none"):
                self.fp_provider = prov

    def _on_plan(self, plan):
        with self.lock:
            msgs = self.ctl.apply_plan(plan)
        self.ui_q.put(("info", f"План полёта ({', '.join(sorted(set(v.split(' ')[0] for v in plan.sources.values())))}): "
                               f"{plan.summary()}"))
        for m in msgs:
            self.ui_q.put(("hint_text", m))

    # ---------- голос ----------
    def init_voice(self):
        if not self.voice_on:
            return
        vc = self.cfg["voice"]
        from .voice.ptt import PTT
        from .voice.stt import Recorder, make_stt
        from .voice.tts import Speaker, make_tts
        # 1) Микрофон и тангента — сразу, до загрузки тяжёлых моделей
        if self.pilot_bot is None:
            self.recorder = Recorder(vc.get("input_device"), vc.get("host_api"))
            try:
                self.recorder._resolve()
                self.ui_q.put(("info", f"Микрофон: {self.recorder.describe()}"))
            except Exception as e:
                log.error("Микрофон: %s", e)
                self.ui_q.put(("hint_text", f"Микрофон: {e}"))
            try:
                self.ptt = PTT(vc.get("ptt_key"), vc.get("ptt_joystick"), self._ptt_down, self._ptt_up)
                self.ptt.start()
                self.ui_q.put(("info", f"Тангента: клавиша '{vc.get('ptt_key')}'"
                                       + (f", джойстик {vc.get('ptt_joystick')}" if vc.get("ptt_joystick") else "")))
            except Exception as e:
                log.exception("Тангента")
                self.ui_q.put(("hint_text", f"Тангента не запустилась: {e}"))
        # 2) Синтез речи
        self.ui_q.put(("info", "Загрузка синтеза речи…"))
        try:
            tts = make_tts(vc)
            tts.synth_lock = threading.Lock()
            tts.play_lock = threading.Lock()
            ptt_down = lambda: bool(self.ptt and self.ptt.down)
            self.speaker = Speaker(tts, vc, is_ptt_down=ptt_down, synth_lock=tts.synth_lock, play_lock=tts.play_lock)
            voice_name = getattr(tts, "voice_name", "") or ""
            if tts.name == "pyttsx3" and voice_name:
                log.info("Озвучка диспетчера: движок %s, голос SAPI %s", tts.name, voice_name)
            else:
                log.info("Озвучка диспетчера: движок %s", tts.name)
            from .voice.ai_radio import AiRadioVoice
            self.ai_voice = AiRadioVoice(
                tts, vc, is_ptt_down=ptt_down, synth_lock=tts.synth_lock, play_lock=tts.play_lock,
            )
        except Exception as e:
            log.exception("Синтез речи")
            self.ui_q.put(("hint_text", f"Синтез речи не загрузился: {e}"))
        # 3) Распознавание (большая модель Vosk грузится до минуты)
        if self.pilot_bot is None:
            self.ui_q.put(("info", f"Загрузка распознавания речи ({vc.get('stt_engine')}: "
                                   f"{vc.get('vosk_model_path') if vc.get('stt_engine', 'vosk') == 'vosk' else vc.get('whisper_model')})…"))
            t0 = time.time()
            try:
                from .phraseology.callsign import alias_tokens
                extra = [self.cfg["callsign"]["spoken"]] + list(alias_tokens()) + \
                    [u.callsign for u in self.airspace.all_units()] + \
                    [a.name for a in self.airspace.airports.values()] + [a.name_gen for a in self.airspace.airports.values()]
                self.stt = make_stt(vc, extra)
                if getattr(self.stt, "name", "") == "none":
                    self.ui_q.put(("hint_text", "Распознавание недоступно: модель не найдена. Проверьте voice.vosk_model_path "
                                                "(папка должна содержать am/, conf/, graph/)."))
                else:
                    self.ui_q.put(("info", f"Распознавание готово за {time.time() - t0:.0f} с"))
            except Exception as e:
                log.exception("Распознавание")
                self.ui_q.put(("hint_text", f"Распознавание не загрузилось: {e}"))
        self.ui_q.put(("info", "Голос готов"))

    def _ptt_down(self):
        self.radio.set_ptt(True)
        self.ui_q.put(("ptt", True))
        log.info("Тангента нажата")
        if self.recorder is None:
            self.ui_q.put(("hint_text", "Микрофон ещё не инициализирован"))
            return
        try:
            self.recorder.start()
        except Exception as e:
            log.error("Микрофон: %s", e)
            self.ui_q.put(("hint_text", f"Микрофон недоступен: {e}"))

    def _ptt_up(self):
        self.radio.set_ptt(False)
        self.ui_q.put(("ptt", False))
        if self.recorder is None:
            return
        try:
            audio = self.recorder.stop()
        except Exception as e:
            log.error("Остановка записи: %s", e)
            return
        log.info("Тангента отпущена: записано %.1f с, пик %.3f", audio.size / 16000, self.recorder.last_peak)
        if audio.size < 16000 * 0.3:
            self.ui_q.put(("info", "Слишком короткая передача — держите тангенту, пока говорите"))
            return
        if self.recorder.last_peak == 0.0:
            from .voice.audio import PRIVACY_HINT
            self.ui_q.put(("hint_text", "Микрофон записывает тишину. " + PRIVACY_HINT))
            return
        if self.recorder.last_peak < 0.01:
            self.ui_q.put(("info", f"Очень тихий сигнал микрофона (пик {self.recorder.last_peak:.3f}) — "
                                   "увеличьте уровень записи в настройках звука Windows"))
        threading.Thread(target=self._recognize, args=(audio,), daemon=True).start()

    def _recognize(self, audio):
        if self.stt is None:
            self.ui_q.put(("info", "Распознавание ещё загружается — повторите через несколько секунд"))
            return
        text = self.stt.transcribe(audio)
        log.info("Распознано: %r", text)
        if not text.strip():
            self.ui_q.put(("info", "Ничего не распознано"))
            return
        self.pilot_says(text)

    # ---------- обмен ----------
    def set_auto_tune(self, enabled: bool) -> None:
        """Переключатель окна. В config.yaml само не пишется: ключ задаёт старт."""
        on = bool(enabled)
        self.cfg.setdefault("radio", {})["auto_tune_com1"] = on
        self.ctl.auto_tune_com1 = on

    def set_leave_stock_atc(self, leave: bool) -> None:
        """Галка «Не трогать штатный ATC». В файл сама не пишется, голос не останавливает."""
        on = bool(leave)
        traffic = self.cfg.get("traffic")
        if not isinstance(traffic, dict):
            traffic = {}
            self.cfg["traffic"] = traffic
        traffic["leave_stock_atc"] = on
        link = self.plugin_link
        if link is not None:
            link.set_leave_stock_atc(on)

    def pilot_says(self, text: str):
        with self.lock:
            s = self.source.snapshot()
            evs = self.ctl.on_pilot(text, s)
        self._dispatch(evs)
        self._apply_tune()

    def _apply_tune(self) -> None:
        khz = self.ctl.take_tune()
        if not khz:
            return
        try:
            ok, note = self.source.tune_com1(int(khz))
        except Exception as e:
            log.exception("COM1")
            ok, note = False, f"COM1 не перестроен: {e}"
        log.info("COM1 автонастройка %s: %s", "ок" if ok else "нет", note)
        self.ui_q.put(("info" if ok else "hint_text", note))

    def _dispatch(self, evs: List):
        for e in evs:
            if isinstance(e, Transmission):
                log.info("ATC [%s %.3f]: %s", e.unit.callsign, e.unit.freq, e.display)
                self.ui_q.put(("atc", e))
                if self.speaker:
                    self.speaker.say(e.speech, e.unit.type)
            elif isinstance(e, PilotMessage):
                log.info("PILOT: %s  (norm=%r intent=%s)", e.text, e.norm, e.intent)
                self.ui_q.put(("pilot", e))
            elif isinstance(e, Hint):
                log.info("HINT: %s", e.text)
                self.ui_q.put(("hint", e))

    def _on_radio_enqueue(self, tx: RadioTransmission) -> None:
        """Прогреть синтез AI, не задерживая постановку в очередь эфира."""
        voice = self.ai_voice
        if voice is None or tx.role != ROLE_AI:
            return
        voice.on_enqueue(tx)

    def _on_radio_air(self, tx: RadioTransmission) -> None:
        """Слышимая передача AI — в журнал эфира. Цикл игрок–диспетчер сюда не заходит."""
        if tx.role != ROLE_AI or not tx.heard:
            return
        log.info("AI [%s %.3f]: %s", tx.callsign, tx.mhz, tx.text)
        self.ui_q.put(("ai", tx))
        voice = self.ai_voice
        if voice is not None:
            voice.on_air(tx)

    def _tick_radio(self, s) -> None:
        """Обновить COM игрока и продвинуть очередь эфира. Ответы диспетчера игроку не задерживает."""
        self.radio.set_player_from_sim(s)
        if self.ptt is not None:
            self.radio.set_ptt(bool(self.ptt.down))
        self.radio.tick()
        voice = self.ai_voice
        if voice is not None:
            voice.prefetch_pending(self.radio)

    def loop(self, stop: threading.Event):
        while not stop.is_set():
            with self.lock:
                s = self.source.snapshot()
                evs = self.ctl.update(s)
            self._dispatch(evs)
            self._tick_radio(s)
            self._apply_tune()
            if self.pilot_bot is not None and not (self.speaker and self.speaker.busy):
                for txt in self.pilot_bot.step(s):
                    self.pilot_says(txt)
            self.ui_q.put(("state", (s, self.ctl.status(), getattr(self.source, "error", None))))
            pattern = self.pattern
            if pattern is not None:
                from .traffic.kinematics import Wind
                pattern.set_wind(Wind.from_sim(s))
                pattern.set_player(s)
                self.ctl.observe_traffic(pattern.pilots())
            else:
                self._tick_live_traffic(s)
            self._refresh_sequence_nav()
            self._note_csl()
            self._note_tcas()
            self._note_version()
            time.sleep(0.5)

    def _note_csl(self) -> None:
        """Один раз показать, что плагин рисует борта без CSL."""
        link = self.plugin_link
        if link is None or self._csl_warned:
            return
        from .traffic.plugin_link import csl_warning

        text = csl_warning(getattr(link, "status", None))
        if not text:
            return
        self._csl_warned = True
        log.warning("%s", text)
        self.ui_q.put(("csl_warning", text))

    def _note_tcas(self) -> None:
        """Занятые слоты — строка в окне. Диспетчер при этом продолжает говорить."""
        from .traffic.plugin_link import tcas_occupied_message

        link = self.plugin_link
        text = tcas_occupied_message(getattr(link, "status", None) if link is not None else None)
        if text == self._tcas_notice:
            return
        self._tcas_notice = text
        if text:
            log.warning("%s", text)
        self.ui_q.put(("tcas_warning", text or ""))

    def _note_version(self) -> None:
        """Чужая версия плагина — строка в окне. Диспетчер при этом продолжает говорить."""
        from .traffic.plugin_link import plugin_version_warning

        link = self.plugin_link
        text = plugin_version_warning(getattr(link, "status", None) if link is not None else None)
        if text == self._version_notice:
            return
        self._version_notice = text
        if text:
            log.warning("%s", text)
        self.ui_q.put(("version_warning", text or ""))

    def _refresh_sequence_nav(self) -> None:
        """Полосы и РД из кэша X-Plane. Без кэша очередь живёт по фазам и именам ВПП."""
        nav = getattr(self.ctl, "nav", None)
        seq = getattr(self, "sequencer", None)
        if nav is None or seq is None:
            return
        icao = ""
        try:
            icao = str(self.ctl.dep.icao or "")
        except Exception:
            icao = ""
        if not icao:
            return
        try:
            from .ai.sequence import strips_from_cache_rows
            network = nav.taxi_network(icao) if hasattr(nav, "taxi_network") else None
            rows = nav.runways(icao) if hasattr(nav, "runways") else ()
            if network is not None:
                seq.set_taxi_network(network)
            strips = strips_from_cache_rows(rows)
            if strips:
                seq.set_strips(strips)
        except Exception:
            log.exception("Очередь ВПП: навданные")

    def _load_navdata(self) -> None:
        from .navdata.service import prepare_navdata

        def progress(message: str, fraction: float) -> None:
            self.ui_q.put(("nav_progress", f"{message} ({int(fraction * 100)}%)"))

        try:
            result = prepare_navdata(self.cfg, progress)
        except Exception:
            log.exception("Навигационные данные")
            self.ui_q.put(("info", "Навигационные данные X-Plane не собраны, остаются yaml."))
            return
        with self.lock:
            notes = result.apply(self.airspace, self.ctl)
            self._refresh_sequence_nav()
        for note in notes:
            self.ui_q.put(("info", note))

    def _start_plugin_link(self) -> None:
        """Сокет к плагину только при traffic.enabled. Занятый порт диспетчера не роняет."""
        traffic = self.cfg.get("traffic") or {}
        if not traffic.get("enabled"):
            log.info("Трафик выключен (traffic.enabled=false в config.yaml)")
            return
        log.info("Трафик включён (traffic.enabled=true)")
        self._live_failed = False
        try:
            from .traffic.plugin_link import PluginLink
            self.plugin_link = PluginLink.from_config(self.cfg)
            self.plugin_link.start()
        except Exception:
            log.exception("Трафик: сокет плагина не открыт")
            link = self.plugin_link
            self.plugin_link = None
            if link is not None:
                link.close()
            return
        if self.plugin_link.socket is not None:
            log.info("Трафик: слушаем %s", self.plugin_link.listen_port)

    def _stop_plugin_link(self) -> None:
        self._stop_live_traffic()
        link = self.plugin_link
        self.plugin_link = None
        if link is not None:
            link.close()

    def start(self):
        self.source.start()
        if self.fp_provider:
            self.fp_provider.start()
        self._start_plugin_link()
        if self.traffic_pattern:
            self._start_pattern()
        elif self.traffic_poc:
            self._start_scripted()
        # Живая сессия стартует в цикле после первого снимка с координатами.
        self.stop_ev = threading.Event()
        threading.Thread(target=self.loop, args=(self.stop_ev,), daemon=True).start()
        threading.Thread(target=self.init_voice, daemon=True).start()
        threading.Thread(target=self._load_navdata, name="navdata", daemon=True).start()

    def start_traffic_poc(self) -> None:
        """Включить сокет плагина и заново проиграть сценарий UUEE."""
        self._stop_pattern()
        self._stop_live_traffic()
        self.traffic_pattern = False
        self.traffic_poc = True
        traffic = self.cfg.get("traffic")
        if not isinstance(traffic, dict):
            traffic = {}
            self.cfg["traffic"] = traffic
        traffic["enabled"] = True
        if self.plugin_link is None:
            self._start_plugin_link()
        self._start_scripted()

    def _start_scripted(self) -> None:
        self._stop_scripted()
        if self.plugin_link is None:
            log.warning("Сценарий UUEE не запущен: сокет плагина не открыт")
            self.ui_q.put(("hint_text", "Сценарий UUEE не запущен: сокет плагина не открыт"))
            return
        try:
            from .traffic.scripted import ScriptedTraffic, describe, load_scenario, poc_scenario_path
            scenario = load_scenario(poc_scenario_path())
        except Exception as exc:
            log.exception("Сценарий UUEE")
            self.ui_q.put(("hint_text", f"Сценарий UUEE не прочитан: {exc}"))
            return
        self.scripted = ScriptedTraffic(
            self.plugin_link,
            scenario,
            on_status=lambda text: self.ui_q.put(("info", text)),
        )
        self.scripted.start()
        text = describe(scenario)
        log.info("%s", text)
        self.ui_q.put(("info", text))

    def _stop_scripted(self) -> None:
        traffic = self.scripted
        self.scripted = None
        if traffic is not None:
            traffic.close()

    def start_traffic_pattern(self) -> None:
        """Включить сокет и вести рейс UUEE→UUEE по фазам, без скрипта точек."""
        self._stop_scripted()
        self._stop_live_traffic()
        self.traffic_poc = False
        self.traffic_pattern = True
        traffic = self.cfg.get("traffic")
        if not isinstance(traffic, dict):
            traffic = {}
            self.cfg["traffic"] = traffic
        traffic["enabled"] = True
        if self.plugin_link is None:
            self._start_plugin_link()
        self._start_pattern()

    def _start_pattern(self) -> None:
        self._stop_pattern()
        if self.plugin_link is None:
            log.warning("Рейс UUEE не запущен: сокет плагина не открыт")
            self.ui_q.put(("hint_text", "Рейс UUEE не запущен: сокет плагина не открыт"))
            return
        try:
            from .traffic.kinematics import load_performance
            from .traffic.manager import TrafficManager
            from .traffic.pattern import describe_pattern, uuee_pattern_plan
            from .traffic.pilot import Pilot
            plan = uuee_pattern_plan(self.cfg, use_xplane=True)
            performance = load_performance().get(plan.icao_type)
        except Exception as exc:
            log.exception("Рейс UUEE")
            self.ui_q.put(("hint_text", f"Рейс UUEE не собран: {exc}"))
            return
        manager = TrafficManager(self.plugin_link, traffic=self.cfg.get("traffic"))
        manager.add(Pilot(plan, performance, auto_clear=True))
        manager.start()
        self.pattern = manager
        text = describe_pattern(plan)
        log.info("%s", text)
        self.ui_q.put(("info", text))

    def _stop_pattern(self) -> None:
        manager = self.pattern
        self.pattern = None
        if manager is not None:
            manager.close()

    def _tick_live_traffic(self, state) -> None:
        """Живая сессия аэропорта: позиция игрока, время сима и очередь ВПП."""
        icao = self._live_departure_icao()
        session = None
        link = self.plugin_link
        if link is not None:
            session = getattr(link, "plugin_session", None)
        restarted = (
            self.live is not None
            and self._live_plugin_session
            and session
            and session != self._live_plugin_session
        )
        if session:
            self._live_plugin_session = session
        if restarted or (
            self.live is not None and self._live_icao and icao and self._live_icao != icao
        ):
            self._stop_live_traffic()
            self._live_failed = False
        if self.live is None:
            self._maybe_start_live_traffic(state)
        manager = self.live
        if manager is None:
            return
        from .traffic.kinematics import Wind
        manager.set_wind(Wind.from_sim(state))
        manager.set_player(state)
        self.ctl.observe_traffic(manager.pilots())
        atc = self.live_atc
        if atc is None:
            return
        try:
            qnh = int(round(float(getattr(state, "qnh_hpa", 1013.25) or 1013.25)))
        except (TypeError, ValueError):
            qnh = 1013
        atc.set_qnh(qnh)
        from .traffic.separation import player_from_sim
        atc.set_player_motion(
            player_from_sim(state),
            callsign=str(getattr(self.ctl.r, "callsign", "") or ""),
            taxi_cleared=bool(self.ctl.flags.get("taxi")),
            pushback_cleared=bool(self.ctl.flags.get("pushback")),
        )
        now = float(self.radio.clock())
        last = self._live_atc_t
        dt = 0.5 if last is None else max(0.0, now - last)
        self._live_atc_t = now
        atc.sync(manager.pilots())
        atc.after_traffic(dt if dt > 0.0 else 0.5)
        self._speak_player_taxi_priority(state, atc)

    def _speak_player_taxi_priority(self, state, atc) -> None:
        """Фраза игроку на частоте Руления: ожидание или продолжение."""
        ground = getattr(atc, "ground", None)
        if ground is None:
            return
        hold_for = str(getattr(atc, "player_hold_for", "") or getattr(ground, "player_hold_for", "") or "")
        if hold_for and not getattr(self.ctl, "_traffic_hold_said", False):
            tx = self.ctl.issue_traffic_hold(state, hold_for)
            if tx is not None:
                self._dispatch([tx])
                self.ctl._traffic_hold_said = True
        if getattr(ground, "player_release", False) and getattr(self.ctl, "_traffic_hold_said", False):
            tx = self.ctl.issue_traffic_continue(state)
            if tx is not None:
                self._dispatch([tx])
            ground.player_release = False
            self.ctl._traffic_hold_said = False
            atc.player_hold_said = False
            atc.player_hold_for = ""

    def _live_state_ready(self, state) -> bool:
        """Первый снимок годится, когда есть связь и координаты игрока."""
        if state is None or not getattr(state, "connected", False):
            return False
        lat = getattr(state, "lat", None)
        lon = getattr(state, "lon", None)
        if lat is None or lon is None:
            return False
        try:
            float(lat)
            float(lon)
        except (TypeError, ValueError):
            return False
        return True

    def _maybe_start_live_traffic(self, state=None) -> None:
        """Свой трафик аэропорта вылета, когда сокет открыт и есть apt.dat."""
        if self.live is not None or self._live_failed:
            return
        if self.traffic_poc or self.traffic_pattern:
            return
        traffic = self.cfg.get("traffic") or {}
        if not traffic.get("enabled") or self.plugin_link is None:
            return
        if not self._live_state_ready(state):
            return
        icao = self._live_departure_icao()
        if not icao:
            return
        manager = None
        live_atc = None
        try:
            from .ai.live import LiveTrafficAtc
            from .traffic.manager import TrafficManager
            from .traffic.spawner import TrafficSpawner, airport_from_nav, load_cifp_for
            nav = getattr(self.ctl, "nav", None)
            airport = airport_from_nav(nav, icao)
            if airport is None or not airport.stands:
                return
            field = self.airspace.airports.get(icao) or getattr(self.ctl, "dep", None)
            taxi_network = nav.taxi_network(icao) if nav is not None else None
            try:
                qnh = int(round(float(getattr(state, "qnh_hpa", 1013.25) or 1013.25)))
            except (TypeError, ValueError):
                qnh = 1013
            live_atc = LiveTrafficAtc(
                self.radio, field,
                sequencer=self.sequencer,
                taxi_network=taxi_network,
                qnh=qnh,
            )
            manager = TrafficManager(
                self.plugin_link, traffic=traffic,
                taxi_network=taxi_network,
            )
            seed = traffic.get("seed")
            try:
                seed = None if seed is None else int(seed)
            except (TypeError, ValueError):
                seed = None
            spawner = TrafficSpawner.for_airport(
                manager, airport, traffic=traffic, seed=seed, cfg=self.cfg,
                cifp=load_cifp_for(icao, self.cfg), auto_clear=not live_atc.ready,
            )
            live_atc.taxi_router = spawner.taxi_router
            live_atc.bind_runtime(separation=manager.separation, seed=0 if seed is None else seed)
            if self.sequencer is not None:
                from .ai.sequence import strips_from_apt
                strips = strips_from_apt(airport)
                if strips:
                    self.sequencer.set_strips(strips)
                    manager.separation.set_runways(strips)
                if taxi_network is not None:
                    self.sequencer.set_taxi_network(taxi_network)
            manager.separation.set_taxi_router(spawner.taxi_router)
            manager.attach_spawner(spawner)
            player_lat = float(state.lat)
            player_lon = float(state.lon)
            on_ground = bool(getattr(state, "on_ground", True))
            local_time = getattr(state, "local_time_sec", None)
            spawner.start_session(
                player_lat=player_lat, player_lon=player_lon,
                player_on_ground=on_ground, local_time_sec=local_time,
            )
            live_atc.sync(manager.pilots())
            manager.start()
            self.live = manager
            self.live_atc = live_atc
            self._live_icao = icao
            self._live_atc_t = float(self.radio.clock())
            link = self.plugin_link
            self._live_plugin_session = getattr(link, "plugin_session", None) if link is not None else None
            log.info("Трафик %s: сессия, бортов %s", icao, len(manager.pilots()))
        except Exception:
            log.exception("Трафик: живая сессия не запущена")
            self._live_failed = True
            self.live = None
            self.live_atc = None
            self._live_icao = ""
            self._live_atc_t = None
            if live_atc is not None:
                live_atc.close()
            if manager is not None:
                manager.close()

    def _live_departure_icao(self) -> str:
        planned = str((self.cfg.get("flight_plan") or {}).get("departure") or "").strip().upper()
        current = str(getattr(getattr(self.ctl, "dep", None), "icao", "") or "").strip().upper()
        return current or planned

    def _stop_live_traffic(self) -> None:
        atc = self.live_atc
        self.live_atc = None
        manager = self.live
        self.live = None
        self._live_icao = ""
        self._live_atc_t = None
        self._live_plugin_session = None
        if atc is not None:
            atc.close()
        if manager is not None:
            manager.close()

    def stop(self):
        self.stop_ev.set()
        speaker = self.speaker
        self.speaker = None
        if speaker is not None and hasattr(speaker, "stop"):
            speaker.stop()
        voice = self.ai_voice
        self.ai_voice = None
        if voice is not None:
            voice.close()
        self._stop_scripted()
        self._stop_pattern()
        self._stop_live_traffic()
        self.source.stop()
        if self.fp_provider:
            self.fp_provider.stop()
        nav = getattr(self.ctl, "nav", None)
        if nav is not None:
            nav.close()
        self._stop_plugin_link()


def smoke_check() -> int:
    """Импорт тяжёлых библиотек собранного exe. Код 0 — всё открылось.

    Окно у сборки без консоли, stdout может быть None, поэтому отчёт ещё
    пишется в RU_ATC_SMOKE_REPORT (его задаёт installer/build.ps1) после
    каждого шага: если импорт зависнет, в файле останется имя модуля.

    ``import sounddevice`` сразу вызывает ``Pa_Initialize()`` и на машине без
    звуковой карты (бегун GitHub) зависает на перечислении устройств. Здесь
    DLL только загружается: ``Pa_GetVersion`` инициализации не требует.
    """
    ensure_stdio()
    import ctypes
    import os
    os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
    os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
    os.environ.setdefault("SDL_AUDIODRIVER", "dummy")
    os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
    # До import torch: иначе hub может успеть выбрать каталог в профиле.
    prepare_runtime_caches()

    lines: List[str] = []
    rc = 0
    report = os.environ.get("RU_ATC_SMOKE_REPORT")

    def flush() -> None:
        if not report:
            return
        dest = Path(report)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def ok(text: str) -> None:
        lines.append(f"ок {text}")
        flush()

    def fail(text: str) -> None:
        nonlocal rc
        rc = 1
        lines.append(f"ошибка {text}")
        flush()

    def step(name: str):
        lines.append(f"… {name}")
        flush()
        try:
            __import__(name)
        except Exception as exc:
            fail(f"{name}: {type(exc).__name__}: {exc}")
        else:
            lines.pop()
            ok(name)

    for name in (
        "yaml",
        "numpy",
        "_sounddevice",
        "_sounddevice_data",
        "vosk",
        "torch",
        "omegaconf",
        "scipy.signal",
        "keyboard",
        "pygame",
        "pyttsx3",
        "tkinter",
    ):
        step(name)
    try:
        lines.append("… portaudio dll")
        flush()
        import _sounddevice_data
        dll_path = Path(next(iter(_sounddevice_data.__path__))) / "portaudio-binaries" / "libportaudio64bit.dll"
        if not dll_path.is_file():
            fail(f"нет {dll_path}")
        else:
            lib = ctypes.CDLL(str(dll_path))
            lib.Pa_GetVersion.restype = ctypes.c_int
            lines.pop()
            ok(f"portaudio {dll_path.name} Pa_GetVersion={int(lib.Pa_GetVersion())}")
    except Exception as exc:
        fail(f"portaudio: {type(exc).__name__}: {exc}")
    try:
        from .avatars import avatar_file
        for gender in ("female", "male"):
            path = avatar_file(gender)
            if path is None:
                fail(f"портрет {gender}")
            else:
                ok(f"портрет {path.name}")
    except Exception as exc:
        fail(f"портрет: {type(exc).__name__}: {exc}")
    if getattr(sys, "frozen", False):
        from .config import app_root
        root = app_root()
        expected = Path(sys.executable).resolve().parent
        if root != expected:
            fail(f"app_root {root} (ожидался каталог exe {expected})")
        else:
            ok(f"app_root {root}")
        for rel in ("config.example.yaml", "data/airports.yaml", "data/airspace.yaml", "CHANGELOG.md"):
            path = root / rel
            if path.is_file():
                ok(rel)
            else:
                fail(f"нет файла {path}")
    text = "\n".join(lines) + "\n"
    flush()
    try:
        sys.stdout.write(text)
    except Exception:
        pass
    return rc


def fmt_state(s, st) -> str:
    return (f"[{st['phase']}] {PHASE_RU.get(__import__('ru_atc.phases', fromlist=['Phase']).Phase(st['phase']), '')} | "
            f"COM1 {s.com1_khz / 1000:.3f} | ALT {s.alt_ind_ft:.0f} ft | IAS {s.ias_kt:.0f} | GS {s.gs_kt:.0f} | "
            f"VS {s.vs_fpm:+.0f} | SQ {s.xpdr_code:04d}/{s.xpdr_mode} | Разреш.: {st['cleared']} | "
            f"Орган: {st['controlling']} | План: {st.get('plan', '-')}")


def run_console(app: App):
    print("Русский голосовой диспетчер X-Plane (консоль). Вводите фразы пилота текстом; "
          "'q' — выход, 's' — состояние.")
    app.start()
    last_state = [None]

    def printer():
        while True:
            kind, payload = app.ui_q.get()
            if kind == "atc":
                print(f"\n>>> [{payload.unit.callsign} {payload.unit.freq:.3f}] {payload.display}")
            elif kind == "pilot":
                print(f"<<< ПИЛОТ: {payload.text}   [{payload.intent}]")
            elif kind == "ai":
                print(f">>> [{payload.callsign} {payload.mhz:.3f}] {payload.text}")
            elif kind == "hint":
                print(f"  * {payload.text}")
            elif kind == "nav_progress":
                print(f"  … {payload}")
            elif kind == "info":
                print(f"  i {payload}")
            elif kind == "hint_text":
                print(f"  ! {payload}")
            elif kind == "state":
                last_state[0] = payload
    threading.Thread(target=printer, daemon=True).start()
    try:
        for line in sys.stdin:
            line = line.strip()
            if line in ("q", "quit", "exit"):
                break
            if line == "s" and last_state[0]:
                s, st, err = last_state[0]
                print(fmt_state(s, st) + (f" | ОШИБКА: {err}" if err else ""))
                continue
            if line:
                app.pilot_says(line)
    except KeyboardInterrupt:
        pass
    app.stop()


def parse_args(argv):
    ap = argparse.ArgumentParser(description="Русскоязычный голосовой диспетчер для X-Plane 12")
    ap.add_argument("-c", "--config", help="путь к config.yaml")
    ap.add_argument("--source", choices=["webapi", "udp", "mock"], help="источник данных")
    ap.add_argument("--demo", action="store_true", help="демо: модель полёта + автоматический пилот")
    ap.add_argument("--console", action="store_true", help="консольный интерфейс вместо окна")
    ap.add_argument("--no-voice", action="store_true", help="без голоса (только текст)")
    ap.add_argument("--compact", action="store_true", help="запустить компактной полупрозрачной панелью")
    ap.add_argument("--rebuild-nav", action="store_true",
                    help="пересобрать кэш навигации X-Plane, даже если файлы не менялись")
    ap.add_argument("--dep", help="аэродром вылета (ICAO)")
    ap.add_argument("--arr", help="аэродром назначения (ICAO)")
    ap.add_argument("--traffic-poc", action="store_true",
                    help="три скриптовых борта в UUEE: руление к ВПП 24C, заход и стоянка")
    ap.add_argument("--traffic-pattern", action="store_true",
                    help="AI-рейс UUEE→UUEE по фазам: стоянка, круг и заход на 24C")
    ap.add_argument("-v", "--verbose", action="store_true")
    return ap.parse_args(argv)


def main(argv=None):
    # До любых моделей и torch.hub: у RU-ATC.exe с console=False потоки равны None.
    ensure_stdio()
    if argv is None:
        argv = sys.argv[1:]
    if "--smoke" in argv:
        raise SystemExit(smoke_check())
    a = parse_args(argv)
    cache_problems = prepare_runtime_caches()
    cfg = load_config(a.config)
    if a.source:
        cfg["sim"]["source"] = a.source
    if a.dep:
        cfg["flight_plan"]["departure"] = a.dep.upper()
    if a.arr:
        cfg["flight_plan"]["arrival"] = a.arr.upper()
    if a.demo:
        cfg["sim"]["source"] = "mock"
    if a.compact:
        cfg["ui"]["start_compact"] = True
    if a.rebuild_nav:
        cfg.setdefault("navdata", {})["rebuild"] = True
    if a.traffic_poc or a.traffic_pattern:
        traffic = cfg.get("traffic")
        if not isinstance(traffic, dict):
            traffic = {}
            cfg["traffic"] = traffic
        traffic["enabled"] = True
    logp = setup_logging(cfg.get("log_dir", "logs"), a.verbose)
    for item in cache_problems:
        log.warning("Каталог данных недоступен для записи (нужна папка программы, не профиль): %s", item)
    app = App(
        cfg, demo=a.demo, no_voice=a.no_voice,
        traffic_poc=a.traffic_poc and not a.traffic_pattern,
        traffic_pattern=a.traffic_pattern,
    )
    print(f"RU ATC {__version__}")
    print(f"Лог: {logp}")
    if a.console or (cfg.get("ui") or {}).get("mode") == "console":
        run_console(app)
    else:
        try:
            from .ui import run_tk
        except Exception as e:  # нет tkinter
            print(f"tkinter недоступен ({e}), запускаю консоль")
            run_console(app)
            return
        run_tk(app)


if __name__ == "__main__":
    main()
