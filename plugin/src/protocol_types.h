// Общие структуры кадра v1. Без X-Plane и без сокета.

#pragma once

#include "protocol_limits.h"

#include <cstdint>
#include <optional>
#include <string>
#include <vector>

namespace ruatc {

inline std::string ClipDetail(std::string text) {
    if (text.empty()) {
        text = "ошибка";
    }
    if (text.size() <= static_cast<std::size_t>(kDetailMaxLen)) {
        return text;
    }
    text.resize(static_cast<std::size_t>(kDetailMaxLen));
    while (!text.empty() &&
           (static_cast<unsigned char>(text.back()) & 0xC0) == 0x80) {
        text.pop_back();
    }
    if (!text.empty() &&
        (static_cast<unsigned char>(text.back()) & 0x80) != 0) {
        text.pop_back();
    }
    if (text.empty()) {
        return "ошибка";
    }
    return text;
}

struct LightPatch {
    std::optional<bool> taxi;
    std::optional<bool> landing;
    std::optional<bool> beacon;
    std::optional<bool> strobe;
    std::optional<bool> nav;
};

struct Command {
    enum class Kind { Spawn, Update, Remove };

    Kind kind = Kind::Update;
    std::string id;
    std::string icao_type;
    std::string callsign;
    std::optional<std::string> airline;
    std::optional<std::string> livery;
    std::optional<std::uint32_t> mode_s;
    std::optional<double> lat;
    std::optional<double> lon;
    std::optional<double> alt_ft;
    std::optional<double> heading;
    std::optional<double> pitch;
    std::optional<double> roll;
    std::optional<double> gs_kt;
    std::optional<double> vs_fpm;
    std::optional<double> t_s;
    std::optional<bool> on_ground;
    std::optional<double> gear;
    std::optional<double> flaps;
    std::optional<double> spoilers;
    std::optional<double> speedbrakes;
    std::optional<double> slats;
    std::optional<double> thrust;
    std::optional<double> reverse;
    std::optional<double> nose_wheel_deg;
    LightPatch lights;
};

struct Datagram {
    std::string op;
    std::uint32_t seq = 0;
    std::string session;
    int part = 1;
    int parts = 1;
    std::vector<Command> commands;
    // Нет поля — старый клиент: штатный ATC не трогаем.
    // mute — приглушить, leave — вернуть и больше не менять.
    bool has_stock_atc = false;
    bool mute_stock_atc = false;
};

// Результат разбора одного UDP-кадра. ok — схему можно отдавать в сессию.
// hello_version_mismatch — отдельный ответ hello_ack с v_ok false, без сессии.
struct ParseOutcome {
    bool ok = false;
    bool hello_version_mismatch = false;
    Datagram datagram;
    std::string code;
    std::string detail;
    bool session_ok = false;
    std::string session;
    bool seq_ok = false;
    std::uint32_t seq = 0;
    bool has_index = false;
    int index = 0;
};

struct StatusError {
    std::string code;
    std::string detail;
    std::optional<std::uint32_t> ref_seq;
    std::optional<int> index;
};

enum class TcasState { Pending, Owned, Busy, Released };

struct AircraftModel {
    std::string id;
    std::string icao_type;
    std::string airline;
    std::string livery;
    std::string callsign;
    std::uint32_t mode_s = 0;
    bool mode_s_explicit = false;
    bool on_ground = false;
    double gear = 0;
    double flaps = 0;
    double spoilers = 0;
    double speedbrakes = 0;
    double slats = 0;
    double thrust = 0;
    double reverse = 0;
    double nose_wheel_deg = 0;
    bool light_taxi = true;
    bool light_landing = false;
    bool light_beacon = true;
    bool light_strobe = false;
    bool light_nav = true;
    double gs_kt = 0;
    bool has_vs = false;
    double vs_fpm = 0;

    struct Kf {
        double lat = 0;
        double lon = 0;
        double alt_ft = 0;
        double heading = 0;
        double pitch = 0;
        double roll = 0;
        double t = 0;
    };

    Kf prev;
    Kf curr;
    bool has_prev = false;
    bool has_pose = false;
    double last_commanded_t = 0;
    bool has_commanded_t = false;

    Kf shown;
    bool has_shown = false;
    double shown_sim_t = 0;
    bool shown_valid = false;
    // Новая поза сбрасывает кэш кадра. Иначе повторный вызов в тот же sim_now
    // рисует предыдущую точку, хотя update уже принят.
    std::uint32_t pose_generation = 0;
    std::uint32_t shown_generation = 0;
    // Показанная механизация догоняет цель кадра с ограничением скорости.
    // spawn ставит её сразу: борт не должен выезжать с убранным шасси.
    double shown_gear = 0;
    double shown_flaps = 0;
    double shown_spoilers = 0;
    double shown_speedbrakes = 0;
    double shown_slats = 0;
    double shown_thrust = 0;
    double shown_reverse = 0;
    double shown_nose_wheel_deg = 0;
    double shown_surfaces_t = 0;
    bool shown_surfaces_valid = false;
};

struct RenderPose {
    double lat = 0;
    double lon = 0;
    double alt_ft = 0;
    double heading = 0;
    double pitch = 0;
    double roll = 0;
    bool on_ground = false;
    double gear = 0;
    double flaps = 0;
    double spoilers = 0;
    double speedbrakes = 0;
    double slats = 0;
    double thrust = 0;
    double reverse = 0;
    double nose_wheel_deg = 0;
    bool light_taxi = false;
    bool light_landing = false;
    bool light_beacon = false;
    bool light_strobe = false;
    bool light_nav = false;
};

}  // namespace ruatc
