#include "protocol_emit.h"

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

std::string Dump(const json& value) {
    return value.dump(-1, ' ', false);
}

std::string ClipName(std::string text) {
    if (text.size() <= static_cast<std::size_t>(kCslNameMaxLen)) {
        return text;
    }
    text.resize(static_cast<std::size_t>(kCslNameMaxLen));
    while (!text.empty() && (static_cast<unsigned char>(text.back()) & 0xC0) == 0x80) {
        text.pop_back();
    }
    if (!text.empty() && (static_cast<unsigned char>(text.back()) & 0x80) != 0) {
        text.pop_back();
    }
    return text;
}

json ErrorItem(const StatusError& error) {
    json item = json::object();
    item["code"] = error.code;
    item["detail"] = ClipDetail(error.detail.empty() ? std::string("ошибка") : error.detail);
    if (error.ref_seq) {
        item["ref_seq"] = *error.ref_seq;
    }
    if (error.index && *error.index >= 0 && *error.index <= 63) {
        item["index"] = *error.index;
    }
    return item;
}

}  // namespace

const char* TcasName(TcasState state) {
    switch (state) {
        case TcasState::Pending:
            return "pending";
        case TcasState::Owned:
            return "owned";
        case TcasState::Busy:
            return "busy";
        case TcasState::Released:
            return "released";
    }
    return "released";
}

std::string EmitHelloAck(const std::string& session, const std::string& plugin_session,
                         std::uint32_t seq, bool v_ok) {
    json message = json::object();
    message["v"] = kProtocolVersion;
    message["op"] = "hello_ack";
    message["seq"] = seq;
    message["session"] = session;
    message["plugin_session"] = plugin_session;
    message["plugin"] = kPluginName;
    message["plugin_version"] = kPluginVersion;
    message["supported"] = json::array({kProtocolVersion});
    message["v_ok"] = v_ok;
    return Dump(message);
}

std::string EmitStatus(const StatusView& view) {
    std::string link = view.link;
    if (link != "up" && link != "timeout" && link != "idle") {
        link = "up";
    }
    TcasState tcas = view.tcas;
    std::string owner = view.tcas_owner;
    std::vector<std::string> ids = view.aircraft_ids;
    int packages = view.csl_packages;
    if (packages < 0) {
        packages = 0;
    }
    if (link == "timeout" || link == "idle") {
        tcas = TcasState::Released;
        owner.clear();
        ids.clear();
    }
    if (tcas == TcasState::Busy && owner.empty()) {
        owner = "unknown";
    }
    const char* csl = packages > 0 ? "ok" : "none";
    json names = json::array();
    if (packages > 0) {
        for (const std::string& raw : view.csl_names) {
            if (names.size() >= static_cast<std::size_t>(kCslNamesMax)) {
                break;
            }
            std::string name = ClipName(raw);
            if (!name.empty()) {
                names.push_back(std::move(name));
            }
        }
    }
    if (static_cast<int>(ids.size()) > kMaxAircraft) {
        ids.resize(static_cast<std::size_t>(kMaxAircraft));
    }
    json errors = json::array();
    const std::size_t begin =
        view.errors.size() > static_cast<std::size_t>(kMaxErrorsRetained)
            ? view.errors.size() - static_cast<std::size_t>(kMaxErrorsRetained)
            : 0;
    for (std::size_t i = begin; i < view.errors.size(); ++i) {
        errors.push_back(ErrorItem(view.errors[i]));
    }
    double sim_time = view.sim_time_s;
    if (!(sim_time >= 0)) {
        sim_time = 0;
    }
    json message = json::object();
    message["v"] = kProtocolVersion;
    message["op"] = "status";
    message["seq"] = view.seq;
    message["session"] = view.session;
    message["plugin_session"] = view.plugin_session;
    message["plugin"] = kPluginName;
    message["plugin_version"] = kPluginVersion;
    message["loaded"] = view.loaded;
    message["sim_time_s"] = sim_time;
    message["paused"] = view.paused;
    message["csl"] = csl;
    message["csl_packages"] = packages;
    message["csl_names"] = std::move(names);
    message["tcas"] = TcasName(tcas);
    message["tcas_owner"] = owner;
    message["aircraft"] = static_cast<int>(ids.size());
    message["aircraft_ids"] = ids;
    message["link"] = link;
    message["errors"] = std::move(errors);
    return Dump(message);
}

std::string EmitError(const std::string& session, const std::string& plugin_session,
                      std::uint32_t seq, const StatusError& error) {
    json message = json::object();
    message["v"] = kProtocolVersion;
    message["op"] = "error";
    message["seq"] = seq;
    message["session"] = session;
    message["plugin_session"] = plugin_session;
    const json item = ErrorItem(error);
    message["code"] = item["code"];
    message["detail"] = item["detail"];
    if (item.contains("ref_seq")) {
        message["ref_seq"] = item["ref_seq"];
    }
    if (item.contains("index")) {
        message["index"] = item["index"];
    }
    return Dump(message);
}

}  // namespace ruatc
