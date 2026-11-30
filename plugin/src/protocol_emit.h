// Сборка ответов плагина: hello_ack, status, error. Компактный UTF-8.

#pragma once

#include "protocol_types.h"

#include <cstdint>
#include <string>
#include <vector>

namespace ruatc {

struct StatusView {
    std::string session;
    std::string plugin_session;
    std::uint32_t seq = 1;
    bool loaded = true;
    double sim_time_s = 0;
    bool paused = false;
    int csl_packages = 0;
    std::vector<std::string> csl_names;
    TcasState tcas = TcasState::Released;
    std::string tcas_owner;
    std::vector<std::string> aircraft_ids;
    std::string link = "up";
    std::vector<StatusError> errors;
};

std::string EmitHelloAck(const std::string& session, const std::string& plugin_session,
                         std::uint32_t seq, bool v_ok);

std::string EmitStatus(const StatusView& view);

std::string EmitError(const std::string& session, const std::string& plugin_session,
                      std::uint32_t seq, const StatusError& error);

const char* TcasName(TcasState state);

}  // namespace ruatc
