#include "protocol_session.h"

#include <algorithm>
#include <cmath>
#include <utility>

namespace ruatc {
namespace {

constexpr double kSpawnPitch = 0;
constexpr double kSpawnRoll = 0;
constexpr bool kSpawnOnGround = false;
constexpr double kSpawnRatio = 0;
constexpr bool kLightTaxi = true;
constexpr bool kLightLanding = false;
constexpr bool kLightBeacon = true;
constexpr bool kLightStrobe = false;
constexpr bool kLightNav = true;

AircraftModel* FindId(std::vector<AircraftModel>& list, const std::string& id) {
    for (auto& aircraft : list) {
        if (aircraft.id == id) {
            return &aircraft;
        }
    }
    return nullptr;
}

bool ModeTaken(const std::vector<AircraftModel>& list, std::uint32_t mode, const std::string& self) {
    if (mode == 0) {
        return false;
    }
    for (const auto& aircraft : list) {
        if (aircraft.id != self && aircraft.mode_s_explicit && aircraft.mode_s == mode) {
            return true;
        }
    }
    return false;
}

void ApplyLights(AircraftModel& aircraft, const LightPatch& lights, bool reset_first) {
    if (reset_first) {
        aircraft.light_taxi = kLightTaxi;
        aircraft.light_landing = kLightLanding;
        aircraft.light_beacon = kLightBeacon;
        aircraft.light_strobe = kLightStrobe;
        aircraft.light_nav = kLightNav;
    }
    if (lights.taxi) {
        aircraft.light_taxi = *lights.taxi;
    }
    if (lights.landing) {
        aircraft.light_landing = *lights.landing;
    }
    if (lights.beacon) {
        aircraft.light_beacon = *lights.beacon;
    }
    if (lights.strobe) {
        aircraft.light_strobe = *lights.strobe;
    }
    if (lights.nav) {
        aircraft.light_nav = *lights.nav;
    }
}

AircraftModel::Kf PoseOf(const AircraftModel& aircraft) {
    return aircraft.curr;
}

void OverlayPose(AircraftModel::Kf& kf, const Command& command) {
    if (command.lat) {
        kf.lat = *command.lat;
    }
    if (command.lon) {
        kf.lon = *command.lon;
    }
    if (command.alt_ft) {
        kf.alt_ft = *command.alt_ft;
    }
    if (command.heading) {
        kf.heading = *command.heading;
    }
    if (command.pitch) {
        kf.pitch = *command.pitch;
    }
    if (command.roll) {
        kf.roll = *command.roll;
    }
}

double ChooseTime(const AircraftModel& aircraft, const Command& command, double sim_now) {
    if (command.t_s &&
        (!aircraft.has_commanded_t || *command.t_s >= aircraft.last_commanded_t)) {
        return *command.t_s;
    }
    return sim_now;
}

double ClampFinite(double value, double lo, double hi) {
    if (!std::isfinite(value)) {
        return 0.0;
    }
    if (value < lo) {
        return lo;
    }
    if (value > hi) {
        return hi;
    }
    return value;
}

double ClampRatio(double value) {
    return ClampFinite(value, 0.0, 1.0);
}

void SnapSurfaces(AircraftModel& aircraft, double sim_now) {
    aircraft.shown_gear = ClampRatio(aircraft.gear);
    aircraft.shown_flaps = ClampRatio(aircraft.flaps);
    aircraft.shown_spoilers = ClampRatio(aircraft.spoilers);
    aircraft.shown_speedbrakes = ClampRatio(aircraft.speedbrakes);
    aircraft.shown_slats = ClampRatio(aircraft.slats);
    aircraft.shown_thrust = ClampRatio(aircraft.thrust);
    aircraft.shown_reverse = ClampRatio(aircraft.reverse);
    aircraft.shown_nose_wheel_deg = ClampFinite(aircraft.nose_wheel_deg, -90.0, 90.0);
    aircraft.shown_surfaces_t = sim_now;
    aircraft.shown_surfaces_valid = true;
}

double StepToward(double shown, double target, double rate, double dt) {
    if (dt <= 0.0 || rate <= 0.0) {
        return shown;
    }
    const double delta = target - shown;
    const double step = rate * dt;
    if (delta > step) {
        return shown + step;
    }
    if (delta < -step) {
        return shown - step;
    }
    return target;
}

void StepSurfaces(AircraftModel& aircraft, double sim_now, bool paused) {
    if (!aircraft.shown_surfaces_valid) {
        SnapSurfaces(aircraft, sim_now);
        return;
    }
    if (paused) {
        aircraft.shown_surfaces_t = sim_now;
        return;
    }
    double dt = sim_now - aircraft.shown_surfaces_t;
    if (dt < 0.0) {
        dt = 0.0;
    }
    aircraft.shown_gear = ClampRatio(StepToward(aircraft.shown_gear, ClampRatio(aircraft.gear), kGearRate, dt));
    aircraft.shown_flaps = ClampRatio(StepToward(aircraft.shown_flaps, ClampRatio(aircraft.flaps), kFlapRate, dt));
    aircraft.shown_spoilers =
        ClampRatio(StepToward(aircraft.shown_spoilers, ClampRatio(aircraft.spoilers), kSpoilerRate, dt));
    aircraft.shown_speedbrakes = ClampRatio(
        StepToward(aircraft.shown_speedbrakes, ClampRatio(aircraft.speedbrakes), kSpeedbrakeRate, dt));
    aircraft.shown_slats = ClampRatio(StepToward(aircraft.shown_slats, ClampRatio(aircraft.slats), kSlatRate, dt));
    aircraft.shown_thrust = ClampRatio(StepToward(aircraft.shown_thrust, ClampRatio(aircraft.thrust), kThrustRate, dt));
    aircraft.shown_reverse =
        ClampRatio(StepToward(aircraft.shown_reverse, ClampRatio(aircraft.reverse), kReverseRate, dt));
    aircraft.shown_nose_wheel_deg = ClampFinite(
        StepToward(aircraft.shown_nose_wheel_deg, ClampFinite(aircraft.nose_wheel_deg, -90.0, 90.0),
                   kNoseWheelRateDeg, dt),
        -90.0, 90.0);
    aircraft.shown_surfaces_t = sim_now;
}

void PushKeyframe(AircraftModel& aircraft, AircraftModel::Kf next) {
    if (aircraft.has_pose) {
        aircraft.prev = aircraft.curr;
        aircraft.has_prev = true;
    }
    aircraft.curr = next;
    aircraft.has_pose = true;
    aircraft.has_commanded_t = true;
    aircraft.last_commanded_t = next.t;
    ++aircraft.pose_generation;
}

double Lerp(double from, double to, double alpha) {
    return from + (to - from) * alpha;
}

void ForgetOld(std::vector<std::chrono::steady_clock::time_point>& times,
               std::chrono::steady_clock::time_point now) {
    const auto window = std::chrono::duration<double>(1.0);
    times.erase(std::remove_if(times.begin(), times.end(),
                               [&](std::chrono::steady_clock::time_point stamp) {
                                   return now - stamp >= window;
                               }),
                times.end());
}

}  // namespace

double ShortArc(double from, double to) {
    double turned = std::fmod(to - from + 540.0, 360.0);
    if (turned < 0) {
        turned += 360.0;
    }
    return turned - 180.0;
}

double WrapHeading(double degrees) {
    degrees = std::fmod(degrees, 360.0);
    if (degrees < 0) {
        degrees += 360.0;
    }
    return degrees;
}

double WrapLon(double degrees) {
    degrees = std::fmod(degrees + 180.0, 360.0);
    if (degrees < 0) {
        degrees += 360.0;
    }
    return degrees - 180.0;
}

double WrapRoll(double degrees) {
    return WrapLon(degrees);
}

Session::Session(std::string plugin_session) : plugin_session_(std::move(plugin_session)) {}

void Session::SetAccepted(const std::string& session) {
    std::lock_guard<std::mutex> lock(stamp_mu_);
    accepted_for_stamp_ = session;
}

void Session::NoteSchemaRx(const std::string& session,
                           std::chrono::steady_clock::time_point received) {
    if (session.empty()) {
        return;
    }
    std::lock_guard<std::mutex> lock(stamp_mu_);
    bool found = false;
    for (auto& item : stamps_) {
        if (item.first == session) {
            if (received > item.second) {
                item.second = received;
            }
            found = true;
            break;
        }
    }
    if (!found) {
        stamps_.emplace_back(session, received);
    }
    if (stamps_.size() > 16) {
        std::size_t oldest = stamps_.size();
        for (std::size_t i = 0; i < stamps_.size(); ++i) {
            if (stamps_[i].first == accepted_for_stamp_ || stamps_[i].first == session) {
                continue;
            }
            if (oldest == stamps_.size() || stamps_[i].second < stamps_[oldest].second) {
                oldest = i;
            }
        }
        if (oldest < stamps_.size()) {
            stamps_.erase(stamps_.begin() + static_cast<std::ptrdiff_t>(oldest));
        }
    }
}

Session::SeqState Session::CaptureSeq() const {
    return seq_;
}

void Session::RestoreSeq(const SeqState& state) {
    seq_ = state;
}

Session::SeqKind Session::Classify(std::uint32_t seq, int part, int parts) const {
    if (!seq_.has_last) {
        return SeqKind::AcceptNew;
    }
    const std::uint64_t delta =
        (static_cast<std::uint64_t>(seq) + kSeqModulus - seq_.last) % kSeqModulus;
    if (delta == 0) {
        if (seq_.parts_active && seq_.parts_seq == seq) {
            if (parts != seq_.parts_n || part < 1 || part > parts || part > kMaxParts) {
                return SeqKind::PartsMismatch;
            }
            if (seq_.seen[static_cast<std::size_t>(part - 1)]) {
                return SeqKind::Drop;
            }
            return SeqKind::AcceptPart;
        }
        return SeqKind::Drop;
    }
    if (delta < kSeqWindow) {
        return SeqKind::AcceptNew;
    }
    return SeqKind::Drop;
}

void Session::Commit(SeqKind kind, std::uint32_t seq, int part, int parts) {
    if (kind == SeqKind::AcceptNew) {
        seq_.has_last = true;
        seq_.last = seq;
        seq_.parts_active = true;
        seq_.parts_seq = seq;
        seq_.parts_n = parts;
        seq_.seen.fill(false);
        if (part >= 1 && part <= kMaxParts) {
            seq_.seen[static_cast<std::size_t>(part - 1)] = true;
        }
        return;
    }
    if (kind == SeqKind::AcceptPart && part >= 1 && part <= kMaxParts) {
        seq_.seen[static_cast<std::size_t>(part - 1)] = true;
    }
}

bool Session::ApplyOne(std::vector<AircraftModel>& draft, const Command& command, double sim_now,
                       TcasState tcas, std::string& code, std::string& detail) {
    if (command.kind == Command::Kind::Remove) {
        draft.erase(std::remove_if(draft.begin(), draft.end(),
                                   [&](const AircraftModel& aircraft) {
                                       return aircraft.id == command.id;
                                   }),
                    draft.end());
        return true;
    }
    if (command.kind == Command::Kind::Spawn) {
        if (tcas != TcasState::Owned) {
            code = "tcas_busy";
            detail = "tcas";
            return false;
        }
        AircraftModel* existing = FindId(draft, command.id);
        const std::uint32_t wanted = command.mode_s ? *command.mode_s
                                    : existing       ? existing->mode_s
                                                     : 0;
        const bool explicit_mode = command.mode_s ? true : existing && existing->mode_s_explicit;
        if (ModeTaken(draft, wanted, command.id)) {
            code = "mode_s_busy";
            detail = std::to_string(wanted);
            return false;
        }
        if (existing == nullptr && static_cast<int>(draft.size()) >= kMaxAircraft) {
            code = "too_many";
            detail = command.id;
            return false;
        }
        AircraftModel created;
        if (existing != nullptr) {
            created = *existing;
        }
        created.id = command.id;
        created.icao_type = command.icao_type;
        created.callsign = command.callsign;
        created.airline = command.airline ? *command.airline : "";
        created.livery = command.livery ? *command.livery : "";
        created.mode_s = wanted;
        created.mode_s_explicit = explicit_mode;
        created.on_ground = command.on_ground ? *command.on_ground : kSpawnOnGround;
        created.gear = command.gear ? *command.gear : (created.on_ground ? 1.0 : 0.0);
        created.flaps = command.flaps ? *command.flaps : kSpawnRatio;
        created.spoilers = command.spoilers ? *command.spoilers : kSpawnRatio;
        created.speedbrakes = command.speedbrakes ? *command.speedbrakes : kSpawnRatio;
        created.slats = command.slats ? *command.slats : kSpawnRatio;
        created.thrust = command.thrust ? *command.thrust : kSpawnRatio;
        created.reverse = command.reverse ? *command.reverse : kSpawnRatio;
        created.nose_wheel_deg = command.nose_wheel_deg ? *command.nose_wheel_deg : kSpawnRatio;
        created.gs_kt = command.gs_kt ? *command.gs_kt : 0;
        created.has_vs = command.vs_fpm.has_value();
        created.vs_fpm = command.vs_fpm ? *command.vs_fpm : 0;
        ApplyLights(created, command.lights, true);
        AircraftModel::Kf kf;
        kf.lat = command.lat ? *command.lat : 0;
        kf.lon = command.lon ? *command.lon : 0;
        kf.alt_ft = command.alt_ft ? *command.alt_ft : 0;
        kf.heading = command.heading ? *command.heading : 0;
        kf.pitch = command.pitch ? *command.pitch : kSpawnPitch;
        kf.roll = command.roll ? *command.roll : kSpawnRoll;
        kf.t = ChooseTime(created, command, sim_now);
        created.has_prev = false;
        created.has_pose = false;
        created.has_shown = false;
        created.shown_valid = false;
        created.has_commanded_t = false;
        created.shown_surfaces_valid = false;
        PushKeyframe(created, kf);
        SnapSurfaces(created, sim_now);
        if (existing != nullptr) {
            *existing = std::move(created);
        } else {
            draft.push_back(std::move(created));
        }
        return true;
    }

    AircraftModel* existing = FindId(draft, command.id);
    if (existing == nullptr) {
        code = "unknown_id";
        detail = command.id;
        return false;
    }
    if (command.on_ground) {
        existing->on_ground = *command.on_ground;
    }
    if (command.gear) {
        existing->gear = *command.gear;
    }
    if (command.flaps) {
        existing->flaps = *command.flaps;
    }
    if (command.spoilers) {
        existing->spoilers = *command.spoilers;
    }
    if (command.speedbrakes) {
        existing->speedbrakes = *command.speedbrakes;
    }
    if (command.slats) {
        existing->slats = *command.slats;
    }
    if (command.thrust) {
        existing->thrust = *command.thrust;
    }
    if (command.reverse) {
        existing->reverse = *command.reverse;
    }
    if (command.nose_wheel_deg) {
        existing->nose_wheel_deg = *command.nose_wheel_deg;
    }
    if (command.gs_kt) {
        existing->gs_kt = *command.gs_kt;
    }
    if (command.vs_fpm) {
        existing->has_vs = true;
        existing->vs_fpm = *command.vs_fpm;
    }
    ApplyLights(*existing, command.lights, false);
    AircraftModel::Kf kf = PoseOf(*existing);
    OverlayPose(kf, command);
    kf.t = ChooseTime(*existing, command, sim_now);
    PushKeyframe(*existing, kf);
    return true;
}

bool Session::ApplyAll(const Datagram& datagram, double sim_now, TcasState tcas, StatusError& error) {
    std::vector<AircraftModel> draft = aircraft_;
    for (std::size_t i = 0; i < datagram.commands.size(); ++i) {
        std::string code;
        std::string detail;
        if (!ApplyOne(draft, datagram.commands[i], sim_now, tcas, code, detail)) {
            error.code = code;
            error.detail = ClipDetail(detail);
            error.ref_seq = datagram.seq;
            if (datagram.op == "batch") {
                error.index = static_cast<int>(i);
            }
            return false;
        }
    }
    aircraft_ = std::move(draft);
    return true;
}

IngestResult Session::Ingest(const Datagram& datagram, double sim_now, TcasState tcas) {
    IngestResult result;
    const bool hello = datagram.op == "hello";
    if (!has_session_) {
        if (!hello) {
            result.send_error = true;
            result.error.code = "no_session";
            result.error.detail = "нет сессии";
            result.error.ref_seq = datagram.seq;
            Remember(result.error);
            return result;
        }
        aircraft_.clear();
        has_session_ = true;
        session_id_ = datagram.session;
        terminal_link_.clear();
        seq_ = SeqState{};
        Commit(SeqKind::AcceptNew, datagram.seq, 1, 1);
        SetAccepted(session_id_);
        result.same_session = true;
        result.send_hello_ack = true;
        result.v_ok = true;
        result.send_status = true;
        result.acquire_tcas = tcas != TcasState::Owned && tcas != TcasState::Pending;
        return result;
    }
    if (datagram.session != session_id_) {
        if (!hello) {
            result.send_error = true;
            result.error.code = "wrong_session";
            result.error.detail = ClipDetail(datagram.session);
            result.error.ref_seq = datagram.seq;
            Remember(result.error);
            return result;
        }
        aircraft_.clear();
        session_id_ = datagram.session;
        terminal_link_.clear();
        seq_ = SeqState{};
        Commit(SeqKind::AcceptNew, datagram.seq, 1, 1);
        SetAccepted(session_id_);
        result.same_session = true;
        result.send_hello_ack = true;
        result.v_ok = true;
        result.send_status = true;
        return result;
    }

    result.same_session = true;
    if (hello) {
        const SeqKind kind = Classify(datagram.seq, 1, 1);
        if (kind == SeqKind::AcceptNew) {
            Commit(kind, datagram.seq, 1, 1);
        }
        result.send_hello_ack = true;
        result.v_ok = true;
        return result;
    }

    const SeqKind kind = Classify(datagram.seq, datagram.part, datagram.parts);
    if (kind == SeqKind::Drop) {
        return result;
    }
    if (kind == SeqKind::PartsMismatch) {
        result.send_error = true;
        result.error.code = "schema";
        result.error.detail = "parts";
        result.error.ref_seq = datagram.seq;
        Remember(result.error);
        return result;
    }
    const SeqState saved = CaptureSeq();
    Commit(kind, datagram.seq, datagram.part, datagram.parts);
    StatusError error;
    if (!ApplyAll(datagram, sim_now, tcas, error)) {
        RestoreSeq(saved);
        result.send_error = true;
        result.error = std::move(error);
        Remember(result.error);
        return result;
    }
    if (datagram.op == "bye") {
        aircraft_.clear();
        has_session_ = false;
        terminal_link_ = "idle";
        seq_ = SeqState{};
        SetAccepted("");
        result.release_tcas = tcas == TcasState::Owned || tcas == TcasState::Pending;
        result.send_status = true;
    } else if (datagram.op == "status_req") {
        result.send_status = true;
    }
    return result;
}

bool Session::PollTimeout(std::chrono::steady_clock::time_point now) {
    if (!has_session_) {
        return false;
    }
    std::optional<std::chrono::steady_clock::time_point> stamp;
    {
        std::lock_guard<std::mutex> lock(stamp_mu_);
        for (const auto& item : stamps_) {
            if (item.first == session_id_) {
                stamp = item.second;
                break;
            }
        }
    }
    if (!stamp) {
        return false;
    }
    if (now - *stamp < std::chrono::duration<double>(kHeartbeatTimeoutS)) {
        return false;
    }
    aircraft_.clear();
    has_session_ = false;
    terminal_link_ = "timeout";
    seq_ = SeqState{};
    SetAccepted("");
    return true;
}

void Session::ClearAircraft() {
    aircraft_.clear();
}

void Session::Remember(StatusError error) {
    error.detail = ClipDetail(error.detail);
    errors_.push_back(std::move(error));
    if (static_cast<int>(errors_.size()) > kMaxErrorsRetained) {
        errors_.erase(errors_.begin(),
                      errors_.begin() + static_cast<std::ptrdiff_t>(errors_.size() - kMaxErrorsRetained));
    }
}

std::optional<std::uint32_t> Session::LastSeq() const {
    if (!seq_.has_last) {
        return std::nullopt;
    }
    return seq_.last;
}

std::vector<std::string> Session::AircraftIds() const {
    std::vector<std::string> ids;
    ids.reserve(aircraft_.size());
    for (const auto& aircraft : aircraft_) {
        ids.push_back(aircraft.id);
    }
    return ids;
}

std::uint32_t Session::NextOutSeq() {
    const std::uint32_t current = out_seq_;
    if (out_seq_ == kSeqMax) {
        out_seq_ = 1;
    } else {
        ++out_seq_;
    }
    return current;
}

bool Session::SamplePose(const std::string& id, double sim_now, bool paused, RenderPose& out) {
    AircraftModel* aircraft = FindId(aircraft_, id);
    if (aircraft == nullptr || !aircraft->has_pose) {
        return false;
    }
    // Пауза держит уже показанную кинематику: сим-время стоит, поза не шагает.
    // Новая команда в тот же sim_now, пока симулятор не на паузе, кэш не оставляет.
    const bool cache_hit = aircraft->shown_valid &&
                           (paused || (sim_now == aircraft->shown_sim_t &&
                                       aircraft->shown_generation == aircraft->pose_generation));
    if (cache_hit) {
        out.lat = aircraft->shown.lat;
        out.lon = aircraft->shown.lon;
        out.alt_ft = aircraft->shown.alt_ft;
        out.heading = aircraft->shown.heading;
        out.pitch = aircraft->shown.pitch;
        out.roll = aircraft->shown.roll;
    } else {
        const AircraftModel::Kf& curr = aircraft->curr;
        AircraftModel::Kf shown = curr;
        if (aircraft->has_prev && curr.t > aircraft->prev.t && sim_now < curr.t) {
            double alpha = 0;
            if (sim_now > aircraft->prev.t) {
                alpha = (sim_now - aircraft->prev.t) / (curr.t - aircraft->prev.t);
            }
            if (alpha < 0) {
                alpha = 0;
            }
            if (alpha > 1) {
                alpha = 1;
            }
            const AircraftModel::Kf& prev = aircraft->prev;
            // Широта линейно. Курс, долгота и крен — короткой дугой:
            // 359→1 даёт +2°, 179→−179 не идёт через нулевой меридиан.
            shown.lat = Lerp(prev.lat, curr.lat, alpha);
            shown.alt_ft = Lerp(prev.alt_ft, curr.alt_ft, alpha);
            shown.pitch = Lerp(prev.pitch, curr.pitch, alpha);
            shown.heading = WrapHeading(prev.heading + ShortArc(prev.heading, curr.heading) * alpha);
            shown.lon = WrapLon(prev.lon + ShortArc(prev.lon, curr.lon) * alpha);
            shown.roll = WrapRoll(prev.roll + ShortArc(prev.roll, curr.roll) * alpha);
        } else {
            shown.heading = WrapHeading(shown.heading);
            shown.lon = WrapLon(shown.lon);
            shown.roll = WrapRoll(shown.roll);
        }
        if (sim_now > curr.t + kHoldAfterS) {
            shown = curr;
            shown.heading = WrapHeading(shown.heading);
            shown.lon = WrapLon(shown.lon);
            shown.roll = WrapRoll(shown.roll);
        }
        aircraft->shown = shown;
        aircraft->shown_sim_t = sim_now;
        aircraft->shown_valid = true;
        aircraft->shown_generation = aircraft->pose_generation;
        out.lat = shown.lat;
        out.lon = shown.lon;
        out.alt_ft = shown.alt_ft;
        out.heading = shown.heading;
        out.pitch = shown.pitch;
        out.roll = shown.roll;
    }
    out.on_ground = aircraft->on_ground;
    StepSurfaces(*aircraft, sim_now, paused);
    out.gear = aircraft->shown_gear;
    out.flaps = aircraft->shown_flaps;
    out.spoilers = aircraft->shown_spoilers;
    out.speedbrakes = aircraft->shown_speedbrakes;
    out.slats = aircraft->shown_slats;
    out.thrust = aircraft->shown_thrust;
    out.reverse = aircraft->shown_reverse;
    out.nose_wheel_deg = aircraft->shown_nose_wheel_deg;
    out.light_taxi = aircraft->light_taxi;
    out.light_landing = aircraft->light_landing;
    out.light_beacon = aircraft->light_beacon;
    out.light_strobe = aircraft->light_strobe;
    out.light_nav = aircraft->light_nav;
    return true;
}

LogAdmit Session::AdmitLog(std::chrono::steady_clock::time_point now, const std::string& key) {
    ForgetOld(log_times_, now);
    const auto window = std::chrono::duration<double>(1.0);
    auto key_it = std::find_if(log_keys_.begin(), log_keys_.end(),
                               [&](const auto& item) { return item.first == key; });
    if (key_it != log_keys_.end() && now - key_it->second < window) {
        bool counted = false;
        for (auto& item : log_suppressed_) {
            if (item.first == key) {
                ++item.second;
                counted = true;
                break;
            }
        }
        if (!counted) {
            log_suppressed_.emplace_back(key, 1);
        }
        return {};
    }
    if (static_cast<int>(log_times_.size()) >= kLogLinesPerSec) {
        return {};
    }
    int suppressed = 0;
    for (auto it = log_suppressed_.begin(); it != log_suppressed_.end(); ++it) {
        if (it->first == key) {
            suppressed = it->second;
            log_suppressed_.erase(it);
            break;
        }
    }
    log_times_.push_back(now);
    if (key_it == log_keys_.end()) {
        log_keys_.emplace_back(key, now);
    } else {
        key_it->second = now;
    }
    if (log_keys_.size() > 64) {
        log_keys_.erase(log_keys_.begin(), log_keys_.begin() + static_cast<std::ptrdiff_t>(log_keys_.size() - 64));
    }
    LogAdmit admit;
    admit.emit = true;
    admit.suppressed = suppressed;
    return admit;
}

bool Session::AdmitErrorDatagram(std::chrono::steady_clock::time_point now) {
    ForgetOld(error_times_, now);
    if (static_cast<int>(error_times_.size()) >= kErrorDatagramsPerSec) {
        return false;
    }
    error_times_.push_back(now);
    return true;
}

Session::Checkpoint Session::Save() const {
    Checkpoint checkpoint;
    checkpoint.aircraft = aircraft_;
    checkpoint.has_session = has_session_;
    checkpoint.session_id = session_id_;
    checkpoint.has_last = seq_.has_last;
    checkpoint.last = seq_.last;
    checkpoint.parts_active = seq_.parts_active;
    checkpoint.parts_seq = seq_.parts_seq;
    checkpoint.parts_n = seq_.parts_n;
    checkpoint.seen = seq_.seen;
    checkpoint.terminal_link = terminal_link_;
    checkpoint.errors = errors_;
    checkpoint.out_seq = out_seq_;
    return checkpoint;
}

void Session::Restore(const Checkpoint& checkpoint) {
    aircraft_ = checkpoint.aircraft;
    has_session_ = checkpoint.has_session;
    session_id_ = checkpoint.session_id;
    seq_.has_last = checkpoint.has_last;
    seq_.last = checkpoint.last;
    seq_.parts_active = checkpoint.parts_active;
    seq_.parts_seq = checkpoint.parts_seq;
    seq_.parts_n = checkpoint.parts_n;
    seq_.seen = checkpoint.seen;
    terminal_link_ = checkpoint.terminal_link;
    errors_ = checkpoint.errors;
    out_seq_ = checkpoint.out_seq;
    SetAccepted(has_session_ ? session_id_ : "");
}

}  // namespace ruatc
