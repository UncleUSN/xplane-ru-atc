// Сессия, окно seq, части кадра, борта и интерполяция.
// Поток сокета сюда не пишет борта: только метку тишины (NoteSchemaRx).
//
// Атомарность — на одну датаграмму, не на весь seq из нескольких частей.
// Части одного seq применяются по мере прихода и в любом порядке: так написан
// протокол. Ошибка схемы или исполнения выбрасывает черновик этой датаграммы
// и не сдвигает last. Уже принятая другая часть того же seq остаётся.

#pragma once

#include "protocol_types.h"

#include <array>
#include <chrono>
#include <cstdint>
#include <mutex>
#include <string>
#include <utility>
#include <vector>

namespace ruatc {

struct IngestResult {
    bool same_session = false;
    bool send_hello_ack = false;
    bool v_ok = true;
    bool send_status = false;
    bool send_error = false;
    bool acquire_tcas = false;
    bool release_tcas = false;
    StatusError error;
};

struct LogAdmit {
    bool emit = false;
    int suppressed = 0;
};

class Session {
public:
    struct Checkpoint {
        std::vector<AircraftModel> aircraft;
        bool has_session = false;
        std::string session_id;
        bool has_last = false;
        std::uint32_t last = 0;
        bool parts_active = false;
        std::uint32_t parts_seq = 0;
        int parts_n = 1;
        std::array<bool, 8> seen{};
        std::string terminal_link;
        std::vector<StatusError> errors;
        std::uint32_t out_seq = 1;
    };

    explicit Session(std::string plugin_session);

    const std::string& PluginSession() const { return plugin_session_; }

    // Кадр прошёл схему. Метка — момент recv, монотонные стенные часы.
    void NoteSchemaRx(const std::string& session,
                      std::chrono::steady_clock::time_point received);

    IngestResult Ingest(const Datagram& datagram, double sim_now, TcasState tcas);

    // Тишина не меньше 3 с по метке приёма. Сим-время сюда не входит.
    bool PollTimeout(std::chrono::steady_clock::time_point now);

    void ClearAircraft();
    void Remember(StatusError error);

    bool HasSession() const { return has_session_; }
    const std::string& SessionId() const { return session_id_; }
    // Пусто, пока сессия жива. После bye — idle, после тишины — timeout.
    const std::string& TerminalLink() const { return terminal_link_; }
    std::optional<std::uint32_t> LastSeq() const;
    const std::vector<AircraftModel>& Aircraft() const { return aircraft_; }
    const std::vector<StatusError>& Errors() const { return errors_; }
    std::vector<std::string> AircraftIds() const;

    std::uint32_t NextOutSeq();
    std::uint32_t PeekOutSeq() const { return out_seq_; }
    void SetOutSeq(std::uint32_t seq) { out_seq_ = seq == 0 ? 1 : seq; }

    bool SamplePose(const std::string& id, double sim_now, bool paused, RenderPose& out);

    LogAdmit AdmitLog(std::chrono::steady_clock::time_point now, const std::string& key);
    bool AdmitErrorDatagram(std::chrono::steady_clock::time_point now);

    Checkpoint Save() const;
    void Restore(const Checkpoint& checkpoint);

private:
    struct SeqState {
        bool has_last = false;
        std::uint32_t last = 0;
        bool parts_active = false;
        std::uint32_t parts_seq = 0;
        int parts_n = 1;
        std::array<bool, 8> seen{};
    };

    enum class SeqKind { AcceptNew, AcceptPart, Drop, PartsMismatch };

    SeqKind Classify(std::uint32_t seq, int part, int parts) const;
    void Commit(SeqKind kind, std::uint32_t seq, int part, int parts);
    SeqState CaptureSeq() const;
    void RestoreSeq(const SeqState& state);
    void SetAccepted(const std::string& session);

    bool ApplyAll(const Datagram& datagram, double sim_now, TcasState tcas, StatusError& error);
    bool ApplyOne(std::vector<AircraftModel>& draft, const Command& command, double sim_now,
                  TcasState tcas, std::string& code, std::string& detail);

    std::string plugin_session_;
    std::vector<AircraftModel> aircraft_;
    bool has_session_ = false;
    std::string session_id_;
    SeqState seq_;
    std::string terminal_link_;
    std::vector<StatusError> errors_;
    std::uint32_t out_seq_ = 1;

    mutable std::mutex stamp_mu_;
    std::vector<std::pair<std::string, std::chrono::steady_clock::time_point>> stamps_;
    std::string accepted_for_stamp_;

    std::vector<std::chrono::steady_clock::time_point> log_times_;
    std::vector<std::pair<std::string, std::chrono::steady_clock::time_point>> log_keys_;
    std::vector<std::pair<std::string, int>> log_suppressed_;
    std::vector<std::chrono::steady_clock::time_point> error_times_;
};

double ShortArc(double from, double to);
double WrapHeading(double degrees);
double WrapLon(double degrees);
double WrapRoll(double degrees);

}  // namespace ruatc
