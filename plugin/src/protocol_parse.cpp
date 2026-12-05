#include "protocol_parse.h"

#include <cmath>
#include <exception>
#include <string>

#if defined(_MSC_VER)
#pragma warning(push, 0)
#elif defined(__GNUC__)
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wunused-parameter"
#endif
#include <nlohmann/json.hpp>
#if defined(_MSC_VER)
#pragma warning(pop)
#elif defined(__GNUC__)
#pragma GCC diagnostic pop
#endif

namespace ruatc {
namespace {

using json = nlohmann::json;

bool Utf8Ok(const std::uint8_t* data, std::size_t size) {
    for (std::size_t i = 0; i < size;) {
        const std::uint8_t c = data[i];
        if (c <= 0x7F) {
            ++i;
            continue;
        }
        std::size_t need = 0;
        std::uint32_t cp = 0;
        if ((c & 0xE0) == 0xC0) {
            if (c < 0xC2) {
                return false;
            }
            need = 2;
            cp = c & 0x1Fu;
        } else if ((c & 0xF0) == 0xE0) {
            need = 3;
            cp = c & 0x0Fu;
        } else if ((c & 0xF8) == 0xF0) {
            if (c > 0xF4) {
                return false;
            }
            need = 4;
            cp = c & 0x07u;
        } else {
            return false;
        }
        if (i + need > size) {
            return false;
        }
        for (std::size_t j = 1; j < need; ++j) {
            if ((data[i + j] & 0xC0) != 0x80) {
                return false;
            }
            cp = (cp << 6) | (data[i + j] & 0x3Fu);
        }
        if (need == 3 && (cp < 0x800 || (cp >= 0xD800 && cp <= 0xDFFF))) {
            return false;
        }
        if (need == 4 && (cp < 0x10000 || cp > 0x10FFFF)) {
            return false;
        }
        i += need;
    }
    return true;
}

bool HasNul(const std::uint8_t* data, std::size_t size) {
    for (std::size_t i = 0; i < size; ++i) {
        if (data[i] == 0) {
            return true;
        }
    }
    return false;
}

// nlohmann разбирает рекурсией. 32 КБ скобок переполняют стек потока,
// и это уже не исключение C++. Глубже контракта v1 кадр не бывает.
constexpr int kMaxJsonDepth = 32;

bool NestingOk(const std::uint8_t* data, std::size_t size) {
    int depth = 0;
    bool in_string = false;
    bool escape = false;
    for (std::size_t i = 0; i < size; ++i) {
        const unsigned char ch = data[i];
        if (in_string) {
            if (escape) {
                escape = false;
                continue;
            }
            if (ch == '\\') {
                escape = true;
                continue;
            }
            if (ch == '"') {
                in_string = false;
            }
            continue;
        }
        if (ch == '"') {
            in_string = true;
            continue;
        }
        if (ch == '{' || ch == '[') {
            ++depth;
            if (depth > kMaxJsonDepth) {
                return false;
            }
        } else if ((ch == '}' || ch == ']') && depth > 0) {
            --depth;
        }
    }
    return true;
}

bool IsHexSession(const std::string& text) {
    if (text.size() != 16) {
        return false;
    }
    for (char ch : text) {
        const bool digit = ch >= '0' && ch <= '9';
        const bool lower = ch >= 'a' && ch <= 'f';
        if (!digit && !lower) {
            return false;
        }
    }
    return true;
}

bool MatchId(const std::string& text) {
    if (text.empty() || text.size() > 32) {
        return false;
    }
    for (char ch : text) {
        const bool ok = (ch >= 'A' && ch <= 'Z') || (ch >= 'a' && ch <= 'z') ||
                        (ch >= '0' && ch <= '9') || ch == '_' || ch == '-';
        if (!ok) {
            return false;
        }
    }
    return true;
}

bool MatchIcao(const std::string& text) {
    if (text.size() < 2 || text.size() > 4) {
        return false;
    }
    for (char ch : text) {
        if (!((ch >= 'A' && ch <= 'Z') || (ch >= '0' && ch <= '9'))) {
            return false;
        }
    }
    return true;
}

bool MatchAirline(const std::string& text) {
    if (text.size() != 3) {
        return false;
    }
    for (char ch : text) {
        if (!((ch >= 'A' && ch <= 'Z') || (ch >= '0' && ch <= '9'))) {
            return false;
        }
    }
    return true;
}

bool MatchLivery(const std::string& text) {
    if (text.empty() || text.size() > 64) {
        return false;
    }
    for (char ch : text) {
        const bool ok = (ch >= 'A' && ch <= 'Z') || (ch >= 'a' && ch <= 'z') ||
                        (ch >= '0' && ch <= '9') || ch == '_' || ch == '-';
        if (!ok) {
            return false;
        }
    }
    return true;
}

bool MatchCallsign(const std::string& text) {
    if (text.empty() || text.size() > 8) {
        return false;
    }
    for (char ch : text) {
        if (!((ch >= 'A' && ch <= 'Z') || (ch >= '0' && ch <= '9'))) {
            return false;
        }
    }
    return true;
}

void ReadIdentity(const json* object, ParseOutcome& out) {
    if (object == nullptr || !object->is_object()) {
        return;
    }
    const auto session = object->find("session");
    if (session != object->end() && session->is_string()) {
        const std::string text = session->get<std::string>();
        if (IsHexSession(text)) {
            out.session_ok = true;
            out.session = text;
        }
    }
    const auto seq = object->find("seq");
    if (seq != object->end() && seq->is_number_integer() && !seq->is_boolean()) {
        try {
            const auto value = seq->is_number_unsigned() ? seq->get<std::uint64_t>()
                                                         : static_cast<std::uint64_t>(seq->get<std::int64_t>());
            if (value >= 1 && value <= kSeqMax) {
                out.seq_ok = true;
                out.seq = static_cast<std::uint32_t>(value);
            }
        } catch (const std::exception&) {
        }
    }
}

ParseOutcome Fail(std::string code, std::string detail, const json* object = nullptr) {
    ParseOutcome out;
    out.code = std::move(code);
    out.detail = ClipDetail(std::move(detail));
    ReadIdentity(object, out);
    return out;
}

bool ReadStockAtc(const json& object, Datagram& datagram, std::string& detail) {
    const auto it = object.find("stock_atc");
    if (it == object.end()) {
        return true;
    }
    if (!it->is_string()) {
        detail = "stock_atc";
        return false;
    }
    const std::string value = it->get<std::string>();
    if (value == "mute") {
        datagram.has_stock_atc = true;
        datagram.mute_stock_atc = true;
        return true;
    }
    if (value == "leave") {
        datagram.has_stock_atc = true;
        datagram.mute_stock_atc = false;
        return true;
    }
    detail = "stock_atc";
    return false;
}

bool TakeUint(const json& value, std::uint64_t& out) {
    if (!value.is_number_integer() || value.is_boolean()) {
        return false;
    }
    try {
        if (value.is_number_unsigned()) {
            out = value.get<std::uint64_t>();
        } else {
            const auto signed_value = value.get<std::int64_t>();
            if (signed_value < 0) {
                return false;
            }
            out = static_cast<std::uint64_t>(signed_value);
        }
    } catch (const std::exception&) {
        return false;
    }
    return true;
}

bool TakeReal(const json& value, double min_value, double max_value, double& out) {
    if (!value.is_number() || value.is_boolean()) {
        return false;
    }
    try {
        out = value.get<double>();
    } catch (const std::exception&) {
        return false;
    }
    return std::isfinite(out) && out >= min_value && out <= max_value;
}

bool OptionalReal(const json& object, const char* key, double min_value, double max_value,
                  std::optional<double>& out, std::string& detail) {
    const auto it = object.find(key);
    if (it == object.end()) {
        return true;
    }
    double value = 0;
    if (!TakeReal(*it, min_value, max_value, value)) {
        detail = key;
        return false;
    }
    out = value;
    return true;
}

bool RequiredReal(const json& object, const char* key, double min_value, double max_value,
                  std::optional<double>& out, std::string& detail) {
    const auto it = object.find(key);
    if (it == object.end()) {
        detail = key;
        return false;
    }
    return OptionalReal(object, key, min_value, max_value, out, detail);
}

bool OptionalString(const json& object, const char* key, bool (*match)(const std::string&),
                    std::optional<std::string>& out, std::string& detail) {
    const auto it = object.find(key);
    if (it == object.end()) {
        return true;
    }
    if (!it->is_string()) {
        detail = key;
        return false;
    }
    std::string text = it->get<std::string>();
    if (!match(text)) {
        detail = key;
        return false;
    }
    out = std::move(text);
    return true;
}

bool RequiredString(const json& object, const char* key, bool (*match)(const std::string&),
                    std::string& out, std::string& detail) {
    std::optional<std::string> value;
    if (!OptionalString(object, key, match, value, detail)) {
        return false;
    }
    if (!value) {
        detail = key;
        return false;
    }
    out = std::move(*value);
    return true;
}

bool OptionalBool(const json& object, const char* key, std::optional<bool>& out, std::string& detail) {
    const auto it = object.find(key);
    if (it == object.end()) {
        return true;
    }
    if (!it->is_boolean()) {
        detail = key;
        return false;
    }
    out = it->get<bool>();
    return true;
}

bool TakeLights(const json& object, LightPatch& lights, std::string& detail) {
    const auto it = object.find("lights");
    if (it == object.end()) {
        return true;
    }
    if (!it->is_object()) {
        detail = "lights";
        return false;
    }
    const char* names[] = {"taxi", "landing", "beacon", "strobe", "nav"};
    std::optional<bool>* slots[] = {&lights.taxi, &lights.landing, &lights.beacon, &lights.strobe,
                                    &lights.nav};
    for (std::size_t i = 0; i < 5; ++i) {
        const auto lamp = it->find(names[i]);
        if (lamp == it->end()) {
            continue;
        }
        if (!lamp->is_boolean()) {
            detail = std::string("lights.") + names[i];
            return false;
        }
        *slots[i] = lamp->get<bool>();
    }
    return true;
}

bool TakeSurfaces(const json& object, Command& command, std::string& detail) {
    if (!OptionalBool(object, "on_ground", command.on_ground, detail)) {
        return false;
    }
    if (!OptionalReal(object, "gear", 0, 1, command.gear, detail) ||
        !OptionalReal(object, "flaps", 0, 1, command.flaps, detail) ||
        !OptionalReal(object, "spoilers", 0, 1, command.spoilers, detail) ||
        !OptionalReal(object, "speedbrakes", 0, 1, command.speedbrakes, detail) ||
        !OptionalReal(object, "slats", 0, 1, command.slats, detail) ||
        !OptionalReal(object, "thrust", 0, 1, command.thrust, detail) ||
        !OptionalReal(object, "reverse", 0, 1, command.reverse, detail) ||
        !OptionalReal(object, "nose_wheel_deg", -90, 90, command.nose_wheel_deg, detail)) {
        return false;
    }
    return TakeLights(object, command.lights, detail);
}

bool TakePose(const json& object, Command& command, bool required, std::string& detail) {
    auto take = [&](const char* key, double min_value, double max_value, std::optional<double>& slot,
                    bool must) {
        if (must) {
            return RequiredReal(object, key, min_value, max_value, slot, detail);
        }
        return OptionalReal(object, key, min_value, max_value, slot, detail);
    };
    if (!take("lat", -90, 90, command.lat, required) ||
        !take("lon", -180, 180, command.lon, required) ||
        !take("alt_ft", kAltFtMin, kAltFtMax, command.alt_ft, required) ||
        !take("heading", 0, 360, command.heading, required)) {
        return false;
    }
    if (!OptionalReal(object, "pitch", -90, 90, command.pitch, detail) ||
        !OptionalReal(object, "roll", -180, 180, command.roll, detail) ||
        !OptionalReal(object, "gs_kt", 0, 2500, command.gs_kt, detail) ||
        !OptionalReal(object, "vs_fpm", -30000, 30000, command.vs_fpm, detail) ||
        !OptionalReal(object, "t_s", 0, 1.0e15, command.t_s, detail)) {
        return false;
    }
    return true;
}

bool TakeCommand(const json& object, Command::Kind kind, Command& command, std::string& detail) {
    if (!object.is_object()) {
        detail = "msgs";
        return false;
    }
    command.kind = kind;
    if (!RequiredString(object, "id", MatchId, command.id, detail)) {
        return false;
    }
    if (kind == Command::Kind::Remove) {
        return true;
    }
    if (kind == Command::Kind::Spawn) {
        if (!RequiredString(object, "icao_type", MatchIcao, command.icao_type, detail) ||
            !RequiredString(object, "callsign", MatchCallsign, command.callsign, detail)) {
            return false;
        }
        if (!OptionalString(object, "airline", MatchAirline, command.airline, detail) ||
            !OptionalString(object, "livery", MatchLivery, command.livery, detail)) {
            return false;
        }
        const auto mode = object.find("mode_s");
        if (mode != object.end()) {
            std::uint64_t value = 0;
            if (!TakeUint(*mode, value) || value < static_cast<std::uint64_t>(kModeSMin) ||
                value > static_cast<std::uint64_t>(kModeSMax)) {
                detail = "mode_s";
                return false;
            }
            command.mode_s = static_cast<std::uint32_t>(value);
        }
    }
    if (!TakePose(object, command, true, detail) || !TakeSurfaces(object, command, detail)) {
        return false;
    }
    return true;
}

bool FillParts(const json& object, Datagram& datagram, std::string& detail) {
    const bool has_part = object.find("part") != object.end();
    const bool has_parts = object.find("parts") != object.end();
    if (datagram.op != "batch") {
        return true;
    }
    if (has_part != has_parts) {
        detail = has_part ? "parts" : "part";
        return false;
    }
    if (!has_part) {
        datagram.part = 1;
        datagram.parts = 1;
        return true;
    }
    std::uint64_t part = 0;
    std::uint64_t parts = 0;
    if (!TakeUint(object.at("part"), part) || !TakeUint(object.at("parts"), parts)) {
        detail = "part";
        return false;
    }
    if (parts < 1 || parts > static_cast<std::uint64_t>(kMaxParts) || part < 1 || part > parts) {
        detail = "part";
        return false;
    }
    datagram.part = static_cast<int>(part);
    datagram.parts = static_cast<int>(parts);
    return true;
}

ParseOutcome ParseObject(const json& object) {
    ParseOutcome ident;
    ReadIdentity(&object, ident);

    const auto op_it = object.find("op");
    const bool op_is_hello =
        op_it != object.end() && op_it->is_string() && op_it->get<std::string>() == "hello";
    const auto version = object.find("v");
    const bool version_is_number = version != object.end() && version->is_number();
    double version_number = 0;
    bool version_numeric_one = false;
    if (version_is_number) {
        try {
            version_number = version->get<double>();
            version_numeric_one = std::isfinite(version_number) && version_number == 1.0;
        } catch (const std::exception&) {
            version_numeric_one = false;
        }
    }
    std::uint64_t version_int = 0;
    const bool version_integer_one =
        version != object.end() && TakeUint(*version, version_int) && version_int == 1;

    if (op_is_hello && ident.session_ok && version_is_number && !version_numeric_one) {
        ParseOutcome out;
        out.hello_version_mismatch = true;
        out.session_ok = true;
        out.session = ident.session;
        out.seq_ok = ident.seq_ok;
        out.seq = ident.seq;
        out.detail = "v";
        return out;
    }
    if (!version_integer_one) {
        if (!version_numeric_one) {
            return Fail("version", "v", &object);
        }
        return Fail("schema", "v", &object);
    }
    if (op_it == object.end() || !op_it->is_string()) {
        return Fail("schema", "op", &object);
    }
    const std::string op = op_it->get<std::string>();
    const bool known = op == "hello" || op == "spawn" || op == "update" || op == "remove" ||
                       op == "heartbeat" || op == "bye" || op == "status_req" || op == "batch";
    if (!known) {
        return Fail("unknown_op", op, &object);
    }
    if (!ident.session_ok || !ident.seq_ok) {
        return Fail("schema", !ident.session_ok ? "session" : "seq", &object);
    }

    Datagram datagram;
    datagram.op = op;
    datagram.seq = ident.seq;
    datagram.session = ident.session;
    std::string detail;
    if (op == "hello") {
        const auto app = object.find("app");
        if (app == object.end() || !app->is_string() || app->get<std::string>() != kAppName) {
            return Fail("schema", "app", &object);
        }
    } else if (op == "spawn" || op == "update" || op == "remove") {
        Command command;
        const Command::Kind kind = op == "spawn" ? Command::Kind::Spawn
                                  : op == "update" ? Command::Kind::Update
                                                   : Command::Kind::Remove;
        if (!TakeCommand(object, kind, command, detail)) {
            return Fail("schema", detail, &object);
        }
        datagram.commands.push_back(std::move(command));
    } else if (op == "batch") {
        const auto msgs = object.find("msgs");
        if (msgs == object.end() || !msgs->is_array()) {
            return Fail("schema", "msgs", &object);
        }
        if (msgs->empty() || msgs->size() > static_cast<std::size_t>(kMaxBatchMessages)) {
            return Fail("schema", "msgs", &object);
        }
        if (!FillParts(object, datagram, detail)) {
            return Fail("schema", detail, &object);
        }
        for (std::size_t i = 0; i < msgs->size(); ++i) {
            const json& item = (*msgs)[i];
            if (!item.is_object()) {
                auto out = Fail("schema", "msgs", &object);
                out.has_index = true;
                out.index = static_cast<int>(i);
                return out;
            }
            const auto item_op = item.find("op");
            if (item_op == item.end() || !item_op->is_string()) {
                auto out = Fail("schema", "op", &object);
                out.has_index = true;
                out.index = static_cast<int>(i);
                return out;
            }
            const std::string name = item_op->get<std::string>();
            Command::Kind kind = Command::Kind::Update;
            if (name == "spawn") {
                kind = Command::Kind::Spawn;
            } else if (name == "update") {
                kind = Command::Kind::Update;
            } else if (name == "remove") {
                kind = Command::Kind::Remove;
            } else {
                auto out = Fail("schema", "op", &object);
                out.has_index = true;
                out.index = static_cast<int>(i);
                return out;
            }
            Command command;
            if (!TakeCommand(item, kind, command, detail)) {
                auto out = Fail("schema", detail, &object);
                out.has_index = true;
                out.index = static_cast<int>(i);
                return out;
            }
            datagram.commands.push_back(std::move(command));
        }
    }
    if (op == "batch" && datagram.commands.empty()) {
        return Fail("schema", "msgs", &object);
    }
    if (op != "batch") {
        std::string ignored;
        if (!FillParts(object, datagram, ignored)) {
            datagram.part = 1;
            datagram.parts = 1;
        }
    }
    if (!ReadStockAtc(object, datagram, detail)) {
        return Fail("schema", detail.empty() ? "stock_atc" : detail, &object);
    }

    ParseOutcome out;
    out.ok = true;
    out.datagram = std::move(datagram);
    out.session_ok = true;
    out.session = out.datagram.session;
    out.seq_ok = true;
    out.seq = out.datagram.seq;
    return out;
}

}  // namespace

ParseOutcome ParseDatagram(const std::uint8_t* data, std::size_t size) {
    try {
        if (data == nullptr) {
            data = reinterpret_cast<const std::uint8_t*>("");
            size = 0;
        }
        if (size > static_cast<std::size_t>(kMaxPacketBytes)) {
            ParseOutcome out = Fail("too_large", "32768");
            if (!HasNul(data, size) && Utf8Ok(data, size) && size > 0 && data[0] == '{' &&
                NestingOk(data, size)) {
                try {
                    const json object = json::parse(data, data + size);
                    if (object.is_object()) {
                        ReadIdentity(&object, out);
                    }
                } catch (const std::exception&) {
                }
            }
            return out;
        }
        if (HasNul(data, size)) {
            return Fail("nul", "nul");
        }
        if (!Utf8Ok(data, size)) {
            return Fail("bad_utf8", "utf-8");
        }
        if (size == 0 || data[0] != '{') {
            return Fail("bad_json", "json");
        }
        if (!NestingOk(data, size)) {
            return Fail("bad_json", "json");
        }
        const std::string text(reinterpret_cast<const char*>(data), size);
        json object;
        try {
            object = json::parse(text);
        } catch (const std::exception&) {
            return Fail("bad_json", "json");
        }
        if (!object.is_object()) {
            return Fail("bad_json", "json");
        }
        return ParseObject(object);
    } catch (const std::exception&) {
        return Fail("bad_json", "json");
    } catch (...) {
        return Fail("bad_json", "json");
    }
}

}  // namespace ruatc
