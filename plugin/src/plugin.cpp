// Плагин трафика: UDP v1 в отдельном потоке, борта XPMP2 только из flight loop.

#include "ini_config.h"
#include "protocol_emit.h"
#include "protocol_limits.h"
#include "protocol_session.h"
#include "traffic_aircraft.h"
#include "udp_server.h"

#include "XPLMDataAccess.h"
#include "XPLMPlanes.h"
#include "XPLMPlugin.h"
#include "XPLMProcessing.h"
#include "XPLMUtilities.h"

#include "XPMPMultiplayer.h"

#include <chrono>
#include <cstdio>
#include <cstdint>
#include <cstring>
#include <exception>
#include <filesystem>
#include <map>
#include <memory>
#include <random>
#include <string>
#include <utility>
#include <vector>

#if defined(_WIN32)
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#endif

namespace {

constexpr const char* kSignature = "ru.atc.traffic";
constexpr const char* kDescription =
    "AI-трафик RU ATC: протокол v1, борта XPMP2 и TCAS.";
constexpr const char* kDefaultIcao = "B738";
constexpr const char* kIniName = "ru-atc-traffic.ini";
constexpr const char* kCfgName = "ru-atc-traffic.cfg";
constexpr const char* kFallbackDir = "fallback";

bool gXpmpReady = false;
std::string gPluginSession;
std::uint32_t gNextOutSeq = 1;

class Bridge;

Bridge* gBridge = nullptr;

void PlanesAvailable(void* refcon);

void Debug(const std::string& text) {
    const std::string line = std::string(ruatc::kLogPrefix) + ": " + text + "\n";
    XPLMDebugString(line.c_str());
}

std::string MakePluginSession() {
    try {
        std::random_device device;
        std::uniform_int_distribution<int> digit(0, 15);
        static const char* hex = "0123456789abcdef";
        std::string out(16, '0');
        for (char& ch : out) {
            ch = hex[digit(device)];
        }
        return out;
    } catch (const std::exception&) {
        const auto ticks = std::chrono::steady_clock::now().time_since_epoch().count();
        char buf[17];
        std::snprintf(buf, sizeof(buf), "%016llx", static_cast<unsigned long long>(ticks));
        return buf;
    }
}

std::filesystem::path PathFromUtf8(const std::string& text) {
#if defined(_WIN32)
    if (text.empty()) {
        return {};
    }
    const int size = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, text.data(),
                                         static_cast<int>(text.size()), nullptr, 0);
    if (size <= 0) {
        return std::filesystem::path(text);
    }
    std::wstring wide(static_cast<std::size_t>(size), L'\0');
    MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, text.data(), static_cast<int>(text.size()),
                        wide.data(), size);
    return std::filesystem::path(wide);
#else
    return std::filesystem::path(text);
#endif
}

int CountCslPackages(const std::string& root) {
    namespace fs = std::filesystem;
    const fs::path base = PathFromUtf8(root);
    std::error_code error;
    if (root.empty() || !fs::exists(base, error)) {
        return 0;
    }
    int count = 0;
    const auto walk = [&](auto&& self, const fs::path& dir, int depth) -> void {
        if (depth > 5) {
            return;
        }
        std::error_code local;
        for (fs::directory_iterator it(dir, local), end; !local && it != end; it.increment(local)) {
            const fs::path entry = it->path();
            std::error_code status_error;
            if (it->is_directory(status_error)) {
                self(self, entry, depth + 1);
            } else if (entry.filename() == "xsb_aircraft.txt") {
                ++count;
            }
        }
    };
    walk(walk, base, 0);
    return count;
}

std::string PluginRoot() {
    char file_path[256] = {};
    XPLMGetPluginInfo(XPLMGetMyID(), nullptr, file_path, nullptr, nullptr);
    const std::string file(file_path);
    if (file.empty()) {
        Debug("XPLMGetPluginInfo не вернул путь к .xpl");
        return {};
    }
    const std::string bin_dir = ruatc::DirName(file);
    const std::string bin_name = ruatc::BaseName(bin_dir);
    if (bin_name == "win_x64" || bin_name == "lin_x64" || bin_name == "mac_x64" || bin_name == "64") {
        return ruatc::DirName(bin_dir);
    }
    return bin_dir;
}

int PrefsCallback(const char* /*section*/, const char* key, int default_value) {
    // Явный mode_s нельзя подменять: иначе XPMP2 тихо выдаст другой номер.
    if (key != nullptr && std::strcmp(key, XPMP_CFG_ITM_HANDLE_DUP_ID) == 0) {
        return 0;
    }
    return default_value;
}

std::string ReadCslPath(const std::string& root) {
    // Канонический файл — ru-atc-traffic.cfg, в нём и порт, и csl_path.
    // Старый ini читается, только если в cfg ключа csl_path нет.
    const std::string cfg_path = ruatc::Join(root, kCfgName);
    bool missing = false;
    bool seen = false;
    const std::string from_cfg = ruatc::ReadCslPathFile(cfg_path, root, &missing, &seen);
    if (seen) {
        if (from_cfg.empty()) {
            Debug("csl_path в " + cfg_path + " пуст");
        }
        return from_cfg;
    }
    const std::string ini_path = ruatc::Join(root, kIniName);
    missing = false;
    seen = false;
    const std::string from_ini = ruatc::ReadCslPathFile(ini_path, root, &missing, &seen);
    if (missing) {
        Debug("нет ключа csl_path в " + cfg_path + " и нет файла " + ini_path);
    } else if (seen && !from_ini.empty()) {
        Debug("csl_path прочитан из " + ini_path + ", его место в " + cfg_path);
    } else if (!seen) {
        Debug("нет ключа csl_path");
    }
    return from_ini;
}

std::string OwnerName(XPLMPluginID id) {
    if (id < 0) {
        return "unknown";
    }
    char name[256] = {};
    XPLMGetPluginInfo(id, name, nullptr, nullptr, nullptr);
    if (name[0] == '\0') {
        return "unknown";
    }
    return name;
}

std::string CurrentOwner() {
    int total = 0;
    int active = 0;
    XPLMPluginID who = -1;
    XPLMCountAircraft(&total, &active, &who);
    if (who == XPLMGetMyID()) {
        return {};
    }
    return OwnerName(who);
}

class Bridge : public ruatc::PoseSink {
public:
    Bridge(int port, int csl_packages)
        : port_(port), csl_packages_(csl_packages), session_(gPluginSession), udp_(port_) {
        session_.SetOutSeq(gNextOutSeq);
        dr_time_ = XPLMFindDataRef("sim/time/total_running_time_sec");
        dr_paused_ = XPLMFindDataRef("sim/time/paused");
    }

    void Start() {
        ruatc::SetPoseSink(this);
        udp_.Start([this](const std::string& session, std::chrono::steady_clock::time_point stamp) {
            session_.NoteSchemaRx(session, stamp);
        });
        XPLMCreateFlightLoop_t params = {};
        params.structSize = sizeof(params);
        params.phase = xplm_FlightLoop_Phase_BeforeFlightModel;
        params.callbackFunc = &Bridge::FlightLoop;
        params.refcon = this;
        loop_ = XPLMCreateFlightLoop(&params);
        if (loop_ != nullptr) {
            XPLMScheduleFlightLoop(loop_, -1.0f, 1);
        } else {
            Debug("flight loop не создан, команды не применяются");
        }
        Debug("протокол v1, слушаю 127.0.0.1:" + std::to_string(port_));
    }

    void Stop() {
        if (loop_ != nullptr) {
            XPLMDestroyFlightLoop(loop_);
            loop_ = nullptr;
        }
        udp_.Stop();
        planes_.clear();
        ReleaseTcas();
        gNextOutSeq = session_.PeekOutSeq();
        ruatc::SetPoseSink(nullptr);
    }

    bool PoseFor(const std::string& id, ruatc::RenderPose& out) override {
        return session_.SamplePose(id, SimTime(), Paused(), out);
    }

    void OnPlanesAvailable() {
        const int owned = XPLMAcquirePlanes(nullptr, nullptr, nullptr);
        if (owned) {
            tcas_ = ruatc::TcasState::Owned;
            tcas_owner_.clear();
            const char* message = XPMPMultiplayerEnable(nullptr, nullptr);
            if (message != nullptr && message[0] != '\0') {
                Debug(message);
            }
        } else {
            tcas_ = ruatc::TcasState::Busy;
            tcas_owner_ = CurrentOwner();
            if (tcas_owner_.empty()) {
                tcas_owner_ = "unknown";
            }
        }
        if (have_peer_ && session_.HasSession()) {
            SendStatus(peer_);
        }
    }

    void OnReleaseRequest(XPLMPluginID from) {
        if (tcas_ != ruatc::TcasState::Owned && tcas_ != ruatc::TcasState::Pending) {
            return;
        }
        session_.ClearAircraft();
        SyncAircraft();
        ReleaseTcas();
        tcas_ = ruatc::TcasState::Busy;
        tcas_owner_ = OwnerName(from);
        last_acquire_ = std::chrono::steady_clock::now();
        Debug("TCAS забрал " + tcas_owner_ + ", борта сняты, сессия жива");
        if (have_peer_ && session_.HasSession()) {
            SendStatus(peer_);
        }
    }

private:
    static float FlightLoop(float /*elapsed*/, float /*since*/, int /*counter*/, void* refcon) {
        auto* self = static_cast<Bridge*>(refcon);
        if (self != nullptr) {
            self->Pump();
        }
        return -1.0f;
    }

    double SimTime() const {
        if (dr_time_ == nullptr) {
            return 0;
        }
        const float value = XPLMGetDataf(dr_time_);
        return value >= 0.f ? static_cast<double>(value) : 0;
    }

    bool Paused() const {
        return dr_paused_ != nullptr && XPLMGetDatai(dr_paused_) != 0;
    }

    void Pump() {
        try {
            const auto now = std::chrono::steady_clock::now();
            for (const auto& line : udp_.Queue().DrainLogs()) {
                EmitLog(now, "bind\t" + line, line);
            }
            for (const auto& fault : udp_.Queue().DrainFaults()) {
                HandleFault(now, fault);
            }
            for (const auto& item : udp_.Queue().DrainDatagrams()) {
                HandleDatagram(now, item);
            }
            if (session_.PollTimeout(now)) {
                SyncAircraft();
                ReleaseTcas();
                Debug("тишина 3 с, борта сняты, TCAS отпущен");
                if (have_peer_) {
                    SendStatus(peer_);
                }
            }
            if (session_.HasSession() && tcas_ != ruatc::TcasState::Owned &&
                tcas_ != ruatc::TcasState::Pending &&
                now - last_acquire_ >= std::chrono::duration<double>(ruatc::kTcasRetryS)) {
                MaybeAcquire(now);
            }
            if (session_.HasSession() && have_peer_ &&
                now - last_status_ >= std::chrono::duration<double>(ruatc::kStatusPeriodS)) {
                SendStatus(peer_);
            }
        } catch (const std::exception& ex) {
            Debug(std::string("flight loop: ") + ex.what());
        } catch (...) {
            Debug("flight loop: исключение");
        }
    }

    void HandleFault(std::chrono::steady_clock::time_point now, const ruatc::QueuedFault& fault) {
        if (fault.outcome.hello_version_mismatch) {
            EmitLog(now, "version\t-1\tv", "hello с другой версией, сессия не открыта");
            if (fault.outcome.session_ok) {
                SendHelloAck(fault.peer, fault.outcome.session, false);
            }
            return;
        }
        if (fault.outcome.code.empty()) {
            return;
        }
        ruatc::StatusError error;
        error.code = fault.outcome.code;
        error.detail = fault.outcome.detail.empty() ? fault.outcome.code : fault.outcome.detail;
        if (fault.outcome.seq_ok) {
            error.ref_seq = fault.outcome.seq;
        }
        if (fault.outcome.has_index) {
            error.index = fault.outcome.index;
        }
        session_.Remember(error);
        LogError(now, error);
        if (fault.outcome.session_ok) {
            SendError(fault.peer, fault.outcome.session, error, now);
        }
    }

    void HandleDatagram(std::chrono::steady_clock::time_point now, const ruatc::QueuedDatagram& item) {
        const auto checkpoint = session_.Save();
        const auto result = session_.Ingest(item.datagram, SimTime(), tcas_);
        if (result.same_session) {
            peer_ = item.peer;
            have_peer_ = true;
        }
        if (result.send_error) {
            LogError(now, result.error);
            if (!item.datagram.session.empty()) {
                SendError(item.peer, item.datagram.session, result.error, now);
            }
            return;
        }
        if (!SyncAircraft()) {
            session_.Restore(checkpoint);
            SyncAircraft();
            ruatc::StatusError error;
            error.code = "internal";
            error.detail = ruatc::ClipDetail(create_error_.empty() ? std::string("xpmp") : create_error_);
            error.ref_seq = item.datagram.seq;
            session_.Remember(error);
            LogError(now, error);
            SendError(item.peer, item.datagram.session, error, now);
            return;
        }
        if (result.send_hello_ack) {
            SendHelloAck(item.peer, session_.SessionId(), result.v_ok);
        }
        if (result.acquire_tcas) {
            MaybeAcquire(now);
        }
        if (result.release_tcas) {
            planes_.clear();
            ReleaseTcas();
        }
        if (result.send_status && have_peer_) {
            SendStatus(result.same_session ? item.peer : peer_);
        }
    }

    bool SyncAircraft() {
        std::map<std::string, const ruatc::AircraftModel*> wanted;
        for (const auto& model : session_.Aircraft()) {
            wanted.emplace(model.id, &model);
        }
        for (auto it = planes_.begin(); it != planes_.end();) {
            if (wanted.find(it->first) == wanted.end()) {
                it = planes_.erase(it);
            } else {
                ++it;
            }
        }
        for (const auto& model : session_.Aircraft()) {
            const auto it = planes_.find(model.id);
            if (it == planes_.end()) {
                if (!CreatePlane(model)) {
                    return false;
                }
                continue;
            }
            ruatc::TrafficAircraft* plane = it->second.get();
            if (model.mode_s_explicit && plane->GetModeS_ID() != model.mode_s) {
                planes_.erase(it);
                if (!CreatePlane(model)) {
                    return false;
                }
                continue;
            }
            if (plane->acIcaoType != model.icao_type || plane->acIcaoAirline != model.airline ||
                plane->acLivery != model.livery || plane->acCallSign != model.callsign) {
                try {
                    plane->ChangeModel(model.icao_type, model.airline, model.livery, model.callsign);
                    plane->label = model.callsign;
                } catch (const std::exception& ex) {
                    Debug(std::string("модель не сменена: ") + ex.what());
                    return false;
                }
            }
        }
        return true;
    }

    bool CreatePlane(const ruatc::AircraftModel& model) {
        ruatc::RenderPose pose;
        if (!session_.SamplePose(model.id, SimTime(), Paused(), pose)) {
            pose.lat = model.curr.lat;
            pose.lon = model.curr.lon;
            pose.alt_ft = model.curr.alt_ft;
            pose.heading = model.curr.heading;
            pose.pitch = model.curr.pitch;
            pose.roll = model.curr.roll;
            pose.on_ground = model.on_ground;
            pose.gear = model.gear;
        }
        try {
            auto plane = std::make_unique<ruatc::TrafficAircraft>(
                model.id, model.icao_type, model.airline, model.livery, model.mode_s, model.callsign,
                pose);
            planes_.emplace(model.id, std::move(plane));
            create_error_.clear();
            return true;
        } catch (const std::exception& ex) {
            create_error_ = ex.what();
            return false;
        } catch (...) {
            create_error_ = "xpmp";
            return false;
        }
    }

    void MaybeAcquire(std::chrono::steady_clock::time_point now) {
        if (!session_.HasSession() || tcas_ == ruatc::TcasState::Owned ||
            tcas_ == ruatc::TcasState::Pending) {
            return;
        }
        last_acquire_ = now;
        const int owned = XPLMAcquirePlanes(nullptr, &PlanesAvailable, nullptr);
        if (owned) {
            tcas_ = ruatc::TcasState::Owned;
            tcas_owner_.clear();
            const char* message = XPMPMultiplayerEnable(nullptr, nullptr);
            if (message != nullptr && message[0] != '\0') {
                Debug(message);
            }
            Debug("TCAS наш");
        } else {
            tcas_ = ruatc::TcasState::Pending;
            Debug("TCAS занят, ждём обратный вызов");
        }
    }

    void ReleaseTcas() {
        if (tcas_ != ruatc::TcasState::Owned && tcas_ != ruatc::TcasState::Pending) {
            return;
        }
        if (XPMPHasControlOfAIAircraft()) {
            XPMPMultiplayerDisable();
        } else {
            XPLMReleasePlanes();
        }
        tcas_ = ruatc::TcasState::Released;
        tcas_owner_.clear();
    }

    void SendHelloAck(const ruatc::Peer& peer, const std::string& session, bool v_ok) {
        const auto bytes =
            ruatc::EmitHelloAck(session, gPluginSession, session_.NextOutSeq(), v_ok);
        udp_.Send(peer, bytes);
    }

    void SendStatus(const ruatc::Peer& peer) {
        ruatc::StatusView view;
        view.session = session_.SessionId();
        if (view.session.empty()) {
            return;
        }
        view.plugin_session = gPluginSession;
        view.seq = session_.NextOutSeq();
        view.loaded = true;
        view.sim_time_s = SimTime();
        view.paused = Paused();
        view.csl_packages = csl_packages_;
        view.tcas = tcas_;
        view.tcas_owner = tcas_owner_;
        view.aircraft_ids = session_.AircraftIds();
        view.link = session_.HasSession() ? "up" : session_.TerminalLink();
        if (view.link.empty()) {
            view.link = "idle";
        }
        view.errors = session_.Errors();
        udp_.Send(peer, ruatc::EmitStatus(view));
        last_status_ = std::chrono::steady_clock::now();
    }

    void SendError(const ruatc::Peer& peer, const std::string& session, const ruatc::StatusError& error,
                   std::chrono::steady_clock::time_point now) {
        if (session.empty() || !session_.AdmitErrorDatagram(now)) {
            return;
        }
        const auto bytes = ruatc::EmitError(session, gPluginSession, session_.NextOutSeq(), error);
        udp_.Send(peer, bytes);
    }

    void LogError(std::chrono::steady_clock::time_point now, const ruatc::StatusError& error) {
        const std::string index = error.index ? std::to_string(*error.index) : "-";
        const std::string key = error.code + "\t" + index + "\t" + error.detail;
        std::string line = error.code + ": " + error.detail;
        EmitLog(now, key, line);
    }

    void EmitLog(std::chrono::steady_clock::time_point now, const std::string& key, std::string line) {
        const ruatc::LogAdmit admit = session_.AdmitLog(now, key);
        if (!admit.emit) {
            return;
        }
        if (admit.suppressed > 0) {
            line += " (ещё " + std::to_string(admit.suppressed) + ")";
        }
        Debug(line);
    }

    int port_ = ruatc::kPluginPort;
    int csl_packages_ = 0;
    std::string create_error_;
    ruatc::Session session_;
    ruatc::UdpServer udp_;
    std::map<std::string, std::unique_ptr<ruatc::TrafficAircraft>> planes_;
    ruatc::TcasState tcas_ = ruatc::TcasState::Released;
    std::string tcas_owner_;
    ruatc::Peer peer_{};
    bool have_peer_ = false;
    XPLMFlightLoopID loop_ = nullptr;
    XPLMDataRef dr_time_ = nullptr;
    XPLMDataRef dr_paused_ = nullptr;
    std::chrono::steady_clock::time_point last_status_{};
    std::chrono::steady_clock::time_point last_acquire_{};
};

void PlanesAvailable(void* /*refcon*/) {
    if (gBridge != nullptr) {
        gBridge->OnPlanesAvailable();
    }
}

void LoadFallback(const std::string& root) {
    // Без единого CSL XPMP2 бросает исключение из конструктора Aircraft.
    // Пакет fallback — одна модель ZZZZ. Точное совпадение чужого ICAO её побеждает.
    const std::string path = ruatc::Join(root, kFallbackDir);
    const char* error = XPMPLoadCSLPackage(path.c_str());
    if (error != nullptr && error[0] != '\0') {
        Debug(std::string("запасная модель не загружена: ") + error);
        return;
    }
    Debug("запасная модель загружена");
}

int LoadCsl(const std::string& root) {
    const std::string path = ReadCslPath(root);
    if (path.empty()) {
        Debug("путь CSL не задан (csl_path в " + std::string(kCfgName) + ")");
        return 0;
    }
    Debug("чтение CSL из " + path);
    const char* error = XPMPLoadCSLPackage(path.c_str());
    if (error != nullptr && error[0] != '\0') {
        Debug(std::string("CSL не загружен: ") + error);
        return 0;
    }
    int packages = CountCslPackages(path);
    if (packages <= 0 && XPMPGetNumberOfInstalledModels() > 0) {
        packages = 1;
    }
    Debug("CSL прочитан, пакетов " + std::to_string(packages));
    return packages < 0 ? 0 : packages;
}

}  // namespace

PLUGIN_API int XPluginStart(char* out_name, char* out_sig, char* out_desc) {
    if (out_name != nullptr) {
        std::snprintf(out_name, 256, "%s", ruatc::kLogPrefix);
    }
    if (out_sig != nullptr) {
        std::snprintf(out_sig, 256, "%s", kSignature);
    }
    if (out_desc != nullptr) {
        std::snprintf(out_desc, 256, "%s", kDescription);
    }
    if (gPluginSession.empty()) {
        gPluginSession = MakePluginSession();
    }
    Debug("плагин загружен, " + std::string(ruatc::kPluginVersion));
    return 1;
}

PLUGIN_API void XPluginStop(void) {
    if (gBridge != nullptr) {
        gBridge->Stop();
        delete gBridge;
        gBridge = nullptr;
    }
    if (gXpmpReady) {
        XPMPMultiplayerCleanup();
        gXpmpReady = false;
    }
    Debug("плагин выгружен");
}

PLUGIN_API int XPluginEnable(void) {
    if (gXpmpReady) {
        return 1;
    }
    try {
        const std::string root = PluginRoot();
        const std::string resources = ruatc::Join(root, "Resources");
        Debug("инициализация XPMP2, ресурсы " + resources);
        const char* error = XPMPMultiplayerInit(ruatc::kLogPrefix, resources.c_str(), PrefsCallback,
                                                kDefaultIcao, ruatc::kLogPrefix);
        if (error != nullptr && error[0] != '\0') {
            Debug(std::string("XPMP2 не инициализирован: ") + error);
            XPMPMultiplayerCleanup();
            return 0;
        }
        gXpmpReady = true;
        const int packages = LoadCsl(root);
        LoadFallback(root);
        bool missing = false;
        const ruatc::ListenPortParse port =
            ruatc::ReadListenPortFile(ruatc::Join(root, kCfgName), &missing);
        if (port.used_default) {
            Debug(port.reason + ", порт " + std::to_string(port.port));
        }
        gBridge = new Bridge(port.port, packages);
        gBridge->Start();
        return 1;
    } catch (const std::exception& ex) {
        Debug(std::string("включение не удалось: ") + ex.what());
        if (gBridge != nullptr) {
            gBridge->Stop();
            delete gBridge;
            gBridge = nullptr;
        }
        if (gXpmpReady) {
            XPMPMultiplayerCleanup();
            gXpmpReady = false;
        }
        return 0;
    } catch (...) {
        Debug("включение не удалось");
        if (gBridge != nullptr) {
            gBridge->Stop();
            delete gBridge;
            gBridge = nullptr;
        }
        if (gXpmpReady) {
            XPMPMultiplayerCleanup();
            gXpmpReady = false;
        }
        return 0;
    }
}

PLUGIN_API void XPluginDisable(void) {
    if (gBridge != nullptr) {
        gBridge->Stop();
        delete gBridge;
        gBridge = nullptr;
    }
    if (!gXpmpReady) {
        return;
    }
    XPMPMultiplayerCleanup();
    gXpmpReady = false;
    Debug("XPMP2 остановлен");
}

PLUGIN_API void XPluginReceiveMessage(XPLMPluginID in_from, int in_msg, void* in_param) {
    (void)in_param;
    if (in_msg == XPLM_MSG_RELEASE_PLANES && gBridge != nullptr) {
        gBridge->OnReleaseRequest(in_from);
    }
}
