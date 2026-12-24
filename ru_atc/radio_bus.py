"""Шина эфира: частоты, очередь передач без перекрытия и слышимость для игрока.

Передачи AI, диспетчера и игрока встают на канал COM. На одной частоте в эфире
только одна передача: сначала выше приоритет, при равенстве — кто раньше встал
в очередь. Игрок с зажатой тангентой занимает свою частоту передачи, новые
реплики на ней ждут отпускания.

Игрок слышит канал, если он совпадает с прослушиваемым COM1 или COM2
(сравнение как у диспетчера: номер канала 8.33/25 кГц) и отправитель в
радиовидимости. Если COM1 и COM2 оба открыты, слышимые передачи тоже не
накладываются: гарнитура одна. На земле при почти нулевой высоте ближняя
связь на аэродроме слышна даже без радиогоризонта.
"""
from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Callable, Iterable, List, Optional, Sequence, Tuple

from .airspace import FIELD_RADIUS_KM, com_channel_khz, haversine_km, mhz_to_khz
from .model import SimState, normalize_com_khz
from .radio_log import RadioHistory

ROLE_AI = "ai"
ROLE_ATC = "atc"
ROLE_PLAYER = "player"
ROLES = (ROLE_AI, ROLE_ATC, ROLE_PLAYER)

# Больше число — раньше в эфир. Игрок выше обычного AI, бедствие выше игрока.
PRIORITY_AI = 10
PRIORITY_ATC = 20
PRIORITY_PLAYER = 30
PRIORITY_EMERGENCY = 40

# Ниже этой высоты оба конца считаются «на земле» для ближней связи аэродрома.
NEAR_GROUND_FT = 50.0
# Пол высоты, как у антенны в radio_horizon_km: иначе на стоянке горизонт нулевой.
_HORIZON_FLOOR_FT = 50.0
_NM_TO_KM = 1.852
# Оценка длительности русской радиофразы, если вызывающий не задал секунды.
_CHARS_PER_SEC = 12.0
_MIN_DURATION_S = 0.8


def normalize_freq_khz(freq) -> int:
    """Частота передачи в номер канала COM, совместимый с ``com_channel_khz``.

    Принимает МГц (118.7), кГц канала (118700), сырой dataref и строку.
    128.595 и 128.600 — один канал, 128.605 — уже соседний.
    """
    if freq is None or freq == "":
        return 0
    if isinstance(freq, str):
        text = freq.strip().replace(",", ".")
        if not text:
            return 0
        try:
            freq = float(text)
        except ValueError:
            return 0
    try:
        value = float(freq)
    except (TypeError, ValueError):
        return 0
    if value <= 0:
        return 0
    if value < 1000.0:
        khz = mhz_to_khz(value)
    else:
        khz = normalize_com_khz(value)
    if not khz:
        return 0
    return com_channel_khz(int(khz))


def same_channel(a, b) -> bool:
    """Один канал COM после той же нормализации, что у диспетчера."""
    left, right = normalize_freq_khz(a), normalize_freq_khz(b)
    return bool(left) and left == right


def estimate_duration_s(text: str) -> float:
    """Длительность по длине фразы, если секунды не заданы."""
    n = len(" ".join(str(text or "").split()))
    if n <= 0:
        return _MIN_DURATION_S
    return max(_MIN_DURATION_S, n / _CHARS_PER_SEC)


def vhf_horizon_km(alt_a_ft: float, alt_b_ft: float) -> float:
    """Радиогоризонт УКВ двух бортов, км: 1.23 × (√h1 + √h2) в морских милях."""
    h1 = _horizon_height_ft(alt_a_ft)
    h2 = _horizon_height_ft(alt_b_ft)
    nm = 1.23 * (math.sqrt(h1) + math.sqrt(h2))
    return nm * _NM_TO_KM


def _as_float(value) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:  # NaN
        return None
    return number


def _missing_position(lat, lon) -> bool:
    """Нет точки: пустые координаты или нули «данных ещё нет»."""
    lat_f, lon_f = _as_float(lat), _as_float(lon)
    if lat_f is None or lon_f is None:
        return True
    return lat_f == 0.0 and lon_f == 0.0


def _horizon_height_ft(alt_ft: float) -> float:
    height = _as_float(alt_ft)
    if height is None:
        height = 0.0
    if height < _HORIZON_FLOOR_FT:
        return _HORIZON_FLOOR_FT
    return height


def _near_ground(alt_ft: Optional[float]) -> bool:
    height = _as_float(alt_ft)
    if height is None:
        return False
    return height <= NEAR_GROUND_FT


def in_vhf_range(
    lat1: Optional[float],
    lon1: Optional[float],
    alt1_ft: Optional[float],
    lat2: Optional[float],
    lon2: Optional[float],
    alt2_ft: Optional[float],
    *,
    near_km: float = FIELD_RADIUS_KM,
) -> bool:
    """Прямая видимость УКВ. Без координат дальность не режем.

    На аэродроме, когда обе высоты почти нулевые, ближняя дистанция
    (по умолчанию 15 км, как своё поле у диспетчера) слышна всегда.
    Нулевые координаты считаются отсутствующей точкой: иначе после связи
    с lat=lon=0 ближний борт оказывался бы за горизонтом.
    """
    if _missing_position(lat1, lon1) or _missing_position(lat2, lon2):
        return True
    try:
        dist = haversine_km(float(lat1), float(lon1), float(lat2), float(lon2))
    except (TypeError, ValueError):
        return True
    if dist != dist:
        return True
    near = _as_float(near_km)
    if near is None:
        near = FIELD_RADIUS_KM
    if _near_ground(alt1_ft) and _near_ground(alt2_ft) and dist <= float(near):
        return True
    h1 = 0.0 if _as_float(alt1_ft) is None else float(alt1_ft)
    h2 = 0.0 if _as_float(alt2_ft) is None else float(alt2_ft)
    return dist <= vhf_horizon_km(h1, h2)


@dataclass
class RadioTransmission:
    """Одна передача в эфире."""

    freq_khz: int
    role: str
    callsign: str
    text: str
    priority: int = PRIORITY_AI
    duration_s: float = 0.0
    lat: Optional[float] = None
    lon: Optional[float] = None
    alt_ft: Optional[float] = None
    aircraft_id: str = ""
    seq: int = 0
    queued_t: float = 0.0
    start_t: Optional[float] = None
    end_t: Optional[float] = None
    heard: bool = False
    logged_heard: bool = False

    def __post_init__(self) -> None:
        self.freq_khz = normalize_freq_khz(self.freq_khz)
        role = str(self.role or ROLE_AI).strip().lower()
        self.role = role if role in ROLES else ROLE_AI
        self.callsign = " ".join(str(self.callsign or "").split())
        self.aircraft_id = " ".join(str(self.aircraft_id or "").split())
        self.text = " ".join(str(self.text or "").split())
        self.priority = int(self.priority)
        duration = float(self.duration_s or 0.0)
        self.duration_s = duration if duration > 0 else estimate_duration_s(self.text)

    @property
    def channel_khz(self) -> int:
        return self.freq_khz

    @property
    def mhz(self) -> float:
        return round(self.freq_khz / 1000.0, 3) if self.freq_khz else 0.0


@dataclass
class PlayerRadio:
    """Что настроено и что слушает самолёт игрока."""

    com1_khz: int = 0
    com2_khz: int = 0
    listen_com1: bool = True
    listen_com2: bool = True
    tx_com: int = 1
    lat: Optional[float] = None
    lon: Optional[float] = None
    alt_ft: Optional[float] = None

    def __post_init__(self) -> None:
        self.com1_khz = normalize_freq_khz(self.com1_khz) if self.com1_khz else 0
        self.com2_khz = normalize_freq_khz(self.com2_khz) if self.com2_khz else 0
        self.listen_com1 = bool(self.listen_com1)
        self.listen_com2 = bool(self.listen_com2)
        self.tx_com = 2 if int(self.tx_com or 1) == 2 else 1

    @classmethod
    def from_sim(cls, state: SimState) -> "PlayerRadio":
        """Снимок COM игрока. COM2 и тумблеры прослушивания — если источник их отдал."""
        alt = getattr(state, "agl_ft", None)
        if alt is None:
            alt = getattr(state, "alt_msl_ft", None)
        lat = getattr(state, "lat", None)
        lon = getattr(state, "lon", None)
        # Нулевые координаты — «позиции нет», даже если связь уже есть.
        if _missing_position(lat, lon):
            lat = lon = None
        alt_ft = _as_float(alt)
        return cls(
            com1_khz=int(getattr(state, "com1_khz", 0) or 0),
            com2_khz=int(getattr(state, "com2_khz", 0) or 0),
            listen_com1=bool(getattr(state, "listen_com1", True)),
            listen_com2=bool(getattr(state, "listen_com2", True)),
            tx_com=int(getattr(state, "tx_com", 1) or 1),
            lat=None if lat is None else float(lat),
            lon=None if lon is None else float(lon),
            alt_ft=alt_ft,
        )

    def listened_channels(self) -> Tuple[int, ...]:
        out: List[int] = []
        if self.listen_com1 and self.com1_khz:
            out.append(self.com1_khz)
        if self.listen_com2 and self.com2_khz and self.com2_khz not in out:
            out.append(self.com2_khz)
        return tuple(out)

    def tx_channel(self) -> int:
        if self.tx_com == 2 and self.com2_khz:
            return self.com2_khz
        return self.com1_khz

    def tuned_to(self, freq) -> bool:
        channel = normalize_freq_khz(freq)
        return bool(channel) and channel in self.listened_channels()


def player_hears(tx: RadioTransmission, player: PlayerRadio, *, near_km: float = FIELD_RADIUS_KM) -> bool:
    """Игрок слышит передачу: свой COM и радиовидимость."""
    if not player.tuned_to(tx.freq_khz):
        return False
    return in_vhf_range(
        tx.lat, tx.lon, tx.alt_ft, player.lat, player.lon, player.alt_ft, near_km=near_km,
    )


@dataclass
class RadioBus:
    """Очередь эфира. ``clock`` — секунды; в тестах подставляют свои часы."""

    clock: Callable[[], float] = time.monotonic
    history: Optional[RadioHistory] = None
    on_air: Optional[Callable[[RadioTransmission], None]] = None
    on_enqueue: Optional[Callable[[RadioTransmission], None]] = None
    near_km: float = FIELD_RADIUS_KM
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _seq: int = 0
    _pending: List[RadioTransmission] = field(default_factory=list)
    _active: List[RadioTransmission] = field(default_factory=list)
    _journal: List[RadioTransmission] = field(default_factory=list)
    _ai_journal: List[RadioTransmission] = field(default_factory=list)
    _player: PlayerRadio = field(default_factory=PlayerRadio)
    _ptt: bool = False

    def set_player(self, player: PlayerRadio) -> None:
        with self._lock:
            self._player = player

    def set_player_from_sim(self, state: SimState) -> None:
        self.set_player(PlayerRadio.from_sim(state))

    def set_ptt(self, down: bool) -> None:
        with self._lock:
            self._ptt = bool(down)

    @property
    def ptt_down(self) -> bool:
        with self._lock:
            return self._ptt

    def player(self) -> PlayerRadio:
        with self._lock:
            return replace(self._player)

    def enqueue(
        self,
        freq,
        role: str,
        callsign: str,
        text: str,
        *,
        priority: Optional[int] = None,
        duration_s: float = 0.0,
        lat: Optional[float] = None,
        lon: Optional[float] = None,
        alt_ft: Optional[float] = None,
        aircraft_id: str = "",
        now: Optional[float] = None,
    ) -> RadioTransmission:
        """Поставить передачу в очередь. В эфир она выйдет на ближайшем ``tick``.

        ``on_enqueue`` вызывается после постановки и не должен ждать синтез:
        очередь эфира от задержки TTS не зависит.
        """
        t = self.clock() if now is None else float(now)
        role_key = str(role or ROLE_AI).strip().lower()
        if priority is None:
            priority = {
                ROLE_PLAYER: PRIORITY_PLAYER,
                ROLE_ATC: PRIORITY_ATC,
                ROLE_AI: PRIORITY_AI,
            }.get(role_key, PRIORITY_AI)
        with self._lock:
            self._seq += 1
            tx = RadioTransmission(
                freq_khz=normalize_freq_khz(freq),
                role=role_key,
                callsign=callsign,
                text=text,
                priority=int(priority),
                duration_s=float(duration_s or 0.0),
                lat=lat,
                lon=lon,
                alt_ft=alt_ft,
                aircraft_id=aircraft_id,
                seq=self._seq,
                queued_t=t,
            )
            if tx.freq_khz:
                self._pending.append(tx)
        callback = self.on_enqueue
        if callback is not None:
            callback(tx)
        return tx

    def tick(self, now: Optional[float] = None) -> List[RadioTransmission]:
        """Закрыть закончившиеся передачи и выпустить следующие. Вернуть стартовавшие."""
        t = self.clock() if now is None else float(now)
        started: List[RadioTransmission] = []
        callbacks: List[RadioTransmission] = []
        with self._lock:
            self._finish_locked(t)
            became_heard = self._refresh_heard_locked()
            started = self._start_ready_locked(t)
            callbacks = list(became_heard) + list(started)
        for tx in callbacks:
            self._publish(tx)
        return started

    def pending(self) -> List[RadioTransmission]:
        with self._lock:
            return list(self._pending)

    def active(self) -> List[RadioTransmission]:
        with self._lock:
            return list(self._active)

    def journal(self) -> List[RadioTransmission]:
        with self._lock:
            return list(self._journal)

    def ai_journal(self) -> List[RadioTransmission]:
        """Передачи AI, которые уже вышли в эфир (все частоты)."""
        with self._lock:
            return list(self._ai_journal)

    def heard_ai(self) -> List[RadioTransmission]:
        """Передачи AI, которые игрок мог слышать."""
        with self._lock:
            return [tx for tx in self._ai_journal if tx.heard]

    def attach_history(self, history: RadioHistory) -> None:
        with self._lock:
            self.history = history

    def hears(self, tx: RadioTransmission) -> bool:
        with self._lock:
            return self._live_hears_locked(tx)

    def _live_hears_locked(self, tx: RadioTransmission) -> bool:
        return player_hears(tx, self._player, near_km=self.near_km)

    def _finish_locked(self, now: float) -> None:
        still: List[RadioTransmission] = []
        for tx in self._active:
            if tx.end_t is not None and tx.end_t <= now:
                continue
            still.append(tx)
        self._active = still

    def _refresh_heard_locked(self) -> List[RadioTransmission]:
        """Если после смены COM передача стала слышна — отметить и отдать в журнал один раз."""
        became: List[RadioTransmission] = []
        for tx in self._active:
            if tx.heard or not self._live_hears_locked(tx):
                continue
            tx.heard = True
            became.append(tx)
        return became

    def _busy_channels_locked(self) -> set:
        return {tx.freq_khz for tx in self._active if tx.freq_khz}

    def _player_audio_busy_locked(self) -> bool:
        # Гарнитура занята тем, что слышно сейчас, а не флагом на момент старта:
        # после ухода с частоты старая передача больше не держит эфир игрока.
        return any(self._live_hears_locked(tx) for tx in self._active)

    def _blocked_by_ptt_locked(self, tx: RadioTransmission) -> bool:
        if not self._ptt:
            return False
        tx_ch = self._player.tx_channel()
        return bool(tx_ch) and tx.freq_khz == tx_ch and tx.role != ROLE_PLAYER

    def _start_ready_locked(self, now: float) -> List[RadioTransmission]:
        started: List[RadioTransmission] = []
        while True:
            nxt = self._pick_locked()
            if nxt is None:
                break
            self._pending.remove(nxt)
            nxt.start_t = now
            nxt.end_t = now + nxt.duration_s
            nxt.heard = self._live_hears_locked(nxt)
            self._active.append(nxt)
            self._journal.append(nxt)
            if nxt.role == ROLE_AI:
                self._ai_journal.append(nxt)
            started.append(nxt)
        return started

    def _pick_locked(self) -> Optional[RadioTransmission]:
        busy = self._busy_channels_locked()
        audio_busy = self._player_audio_busy_locked()
        ready: List[RadioTransmission] = []
        for tx in self._pending:
            if not tx.freq_khz or tx.freq_khz in busy:
                continue
            if self._blocked_by_ptt_locked(tx):
                continue
            heard = self._live_hears_locked(tx)
            if heard and audio_busy:
                continue
            ready.append(tx)
        if not ready:
            return None
        ready.sort(key=lambda item: (-item.priority, item.seq))
        return ready[0]

    def _publish(self, tx: RadioTransmission) -> None:
        history = self.history
        if history is not None and tx.role == ROLE_AI and tx.heard and not tx.logged_heard:
            history.add_ai(tx.callsign, tx.text)
            tx.logged_heard = True
        elif tx.heard:
            tx.logged_heard = True
        callback = self.on_air
        if callback is not None:
            callback(tx)


def audible_now(bus: RadioBus, transmissions: Optional[Iterable[RadioTransmission]] = None) -> List[RadioTransmission]:
    """Сейчас звучащие передачи, которые слышит игрок."""
    items: Sequence[RadioTransmission] = list(transmissions) if transmissions is not None else bus.active()
    return [tx for tx in items if bus.hears(tx)]
