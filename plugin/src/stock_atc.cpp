#include "stock_atc.h"

#include "ini_config.h"
#include "protocol_limits.h"

#include "XPLMDataAccess.h"
#include "XPLMPlanes.h"
#include "XPLMPlugin.h"
#include "XPLMUtilities.h"

#include <cmath>
#include <cstdio>
#include <fstream>
#include <sstream>
#include <string>

#if defined(_WIN32)
#ifndef NOMINMAX
#define NOMINMAX
#endif
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>
#endif

namespace ruatc {
namespace {

constexpr const char* kRadioRef = "sim/operation/sound/radio_volume_ratio";
constexpr const char* kAtisRef = "sim/atc/atis_enabled";
constexpr const char* kFileName = "stock_atc.restore";

float Clamp01(float value) {
    if (!(value >= 0.f)) {
        return 0.f;
    }
    if (value > 1.f) {
        return 1.f;
    }
    return value;
}

#if defined(_WIN32)
std::wstring Utf8ToWide(const std::string& utf8) {
    if (utf8.empty()) {
        return {};
    }
    const int size = MultiByteToWideChar(
        CP_UTF8, MB_ERR_INVALID_CHARS, utf8.data(),
        static_cast<int>(utf8.size()), nullptr, 0);
    if (size <= 0) {
        return {};
    }
    std::wstring wide(static_cast<std::size_t>(size), L'\0');
    const int written = MultiByteToWideChar(
        CP_UTF8, MB_ERR_INVALID_CHARS, utf8.data(),
        static_cast<int>(utf8.size()), wide.data(), size);
    if (written <= 0) {
        return {};
    }
    return wide;
}
#endif

std::ifstream OpenRead(const std::string& path) {
#if defined(_WIN32)
    const std::wstring wide = Utf8ToWide(path);
    if (!wide.empty()) {
        return std::ifstream(wide.c_str());
    }
#endif
    return std::ifstream(path.c_str());
}

std::ofstream OpenWrite(const std::string& path) {
#if defined(_WIN32)
    const std::wstring wide = Utf8ToWide(path);
    if (!wide.empty()) {
        return std::ofstream(wide.c_str(), std::ios::trunc);
    }
#endif
    return std::ofstream(path.c_str(), std::ios::trunc);
}

void RemovePath(const std::string& path) {
    if (path.empty()) {
        return;
    }
#if defined(_WIN32)
    const std::wstring wide = Utf8ToWide(path);
    if (!wide.empty()) {
        _wremove(wide.c_str());
        return;
    }
#endif
    std::remove(path.c_str());
}

}  // namespace

void StockAtc::Log(const std::string& text) const {
    const std::string line = std::string(kLogPrefix) + ": " + text + "\n";
    XPLMDebugString(line.c_str());
}

std::string StockAtc::FilePath() const {
    if (root_.empty()) {
        return {};
    }
    return Join(root_, kFileName);
}

void StockAtc::Bind(std::string plugin_root) {
    root_ = std::move(plugin_root);
    radio_ref_ = XPLMFindDataRef(kRadioRef);
    atis_ref_ = XPLMFindDataRef(kAtisRef);
    if (radio_ref_ == nullptr) {
        Log(std::string("нет dataref ") + kRadioRef);
    }
    if (atis_ref_ == nullptr) {
        Log(std::string("нет dataref ") + kAtisRef);
    }
}

bool StockAtc::ReadRadio(float& value) const {
    if (radio_ref_ == nullptr) {
        return false;
    }
    value = Clamp01(XPLMGetDataf(static_cast<XPLMDataRef>(radio_ref_)));
    return true;
}

bool StockAtc::WriteRadio(float value) const {
    if (radio_ref_ == nullptr) {
        return false;
    }
    XPLMSetDataf(static_cast<XPLMDataRef>(radio_ref_), Clamp01(value));
    return true;
}

bool StockAtc::ReadAtis(int& value) const {
    if (atis_ref_ == nullptr) {
        return false;
    }
    value = XPLMGetDatai(static_cast<XPLMDataRef>(atis_ref_)) != 0 ? 1 : 0;
    return true;
}

bool StockAtc::WriteAtis(int value) const {
    if (atis_ref_ == nullptr) {
        return false;
    }
    XPLMSetDatai(static_cast<XPLMDataRef>(atis_ref_), value != 0 ? 1 : 0);
    return true;
}

bool StockAtc::ReadAi(int& active) const {
    int total = 0;
    int now = 0;
    XPLMPluginID who = XPLM_NO_PLUGIN_ID;
    XPLMCountAircraft(&total, &now, &who);
    if (now < 1) {
        now = 1;
    }
    active = now;
    return true;
}

bool StockAtc::WriteAi(int active) const {
    // Запрет висит, пока сессия ждёт слоты или XPMP2 ими владеет.
    // И когда слоты у другого плагина: его борта не обнуляем и не захватываем.
    if (ai_locked_) {
        return false;
    }
    if (active < 1) {
        active = 1;
    }
    int total = 0;
    int now = 0;
    XPLMPluginID who = XPLM_NO_PLUGIN_ID;
    XPLMCountAircraft(&total, &now, &who);
    const XPLMPluginID mine = XPLMGetMyID();
    bool grabbed = false;
    if (who != mine) {
        if (who != XPLM_NO_PLUGIN_ID) {
            return false;
        }
        if (XPLMAcquirePlanes(nullptr, nullptr, nullptr) == 0) {
            return false;
        }
        grabbed = true;
    }
    XPLMSetActiveAircraftCount(active);
    if (grabbed) {
        XPLMReleasePlanes();
    }
    return true;
}

bool StockAtc::ReadFile(FileState& out) const {
    const std::string path = FilePath();
    if (path.empty()) {
        return false;
    }
    try {
        std::ifstream in = OpenRead(path);
        if (!in) {
            return false;
        }
        std::string line;
        while (std::getline(in, line)) {
            if (line.empty() || line[0] == '#') {
                continue;
            }
            std::istringstream row(line);
            std::string key;
            row >> key;
            if (key == "radio") {
                float value = 1.f;
                if (row >> value && std::isfinite(value)) {
                    out.has_radio = true;
                    out.radio = Clamp01(value);
                }
            } else if (key == "atis") {
                int value = 1;
                if (row >> value) {
                    out.has_atis = true;
                    out.atis = value != 0 ? 1 : 0;
                }
            } else if (key == "ai") {
                int value = 1;
                if (row >> value) {
                    out.has_ai = true;
                    out.ai_active = value < 1 ? 1 : value;
                }
            }
        }
        return out.any();
    } catch (const std::exception&) {
        return false;
    } catch (...) {
        return false;
    }
}

bool StockAtc::WriteFile(const FileState& state) const {
    const std::string path = FilePath();
    if (path.empty()) {
        return false;
    }
    try {
        if (!state.any()) {
            RemoveRestoreFile();
            return true;
        }
        std::ofstream out = OpenWrite(path);
        if (!out) {
            Log("не записан " + path);
            return false;
        }
        out << "# исходные значения штатного ATC, вернуть при выходе\n";
        if (state.has_radio) {
            char buf[64];
            std::snprintf(buf, sizeof(buf), "%.9g", static_cast<double>(state.radio));
            out << "radio " << buf << "\n";
        }
        if (state.has_atis) {
            out << "atis " << (state.atis != 0 ? 1 : 0) << "\n";
        }
        if (state.has_ai) {
            out << "ai " << state.ai_active << "\n";
        }
        return static_cast<bool>(out);
    } catch (const std::exception&) {
        Log("не записан " + path);
        return false;
    } catch (...) {
        Log("не записан " + path);
        return false;
    }
}

void StockAtc::RemoveRestoreFile() const {
    try {
        RemovePath(FilePath());
    } catch (const std::exception&) {
    } catch (...) {
    }
}

void StockAtc::Save() {
    FileState state;
    state.has_radio = radio_held_;
    state.radio = radio_value_;
    state.has_atis = atis_held_;
    state.atis = atis_value_;
    state.has_ai = ai_held_;
    state.ai_active = ai_active_;
    if (!WriteFile(state) && state.any()) {
        Log("исходные значения штатного ATC только в памяти, файл не открылся");
    }
}

bool StockAtc::ApplyFileToSim(FileState& state) {
    bool pending = false;
    if (state.has_radio) {
        if (WriteRadio(state.radio)) {
            state.has_radio = false;
        } else {
            pending = true;
        }
    }
    if (state.has_atis) {
        if (WriteAtis(state.atis)) {
            state.has_atis = false;
        } else {
            pending = true;
        }
    }
    if (state.has_ai) {
        if (WriteAi(state.ai_active)) {
            state.has_ai = false;
        } else {
            pending = true;
        }
    }
    return !pending;
}

void StockAtc::RememberFromSim() {
    if (!radio_held_) {
        float value = 1.f;
        if (ReadRadio(value)) {
            radio_value_ = value;
            radio_held_ = true;
        }
    }
    if (!atis_held_) {
        int value = 1;
        if (ReadAtis(value)) {
            atis_value_ = value;
            atis_held_ = true;
        }
    }
}

void StockAtc::Recover() {
    FileState state;
    if (!ReadFile(state)) {
        startup_pending_ = false;
        return;
    }
    radio_held_ = state.has_radio;
    radio_value_ = state.radio;
    atis_held_ = state.has_atis;
    atis_value_ = state.atis;
    ai_held_ = state.has_ai;
    ai_active_ = state.ai_active;
    if (ApplyFileToSim(state)) {
        radio_held_ = false;
        atis_held_ = false;
        ai_held_ = false;
        RemoveRestoreFile();
        startup_pending_ = false;
        Log("штатный ATC восстановлен после прошлого запуска");
        return;
    }
    radio_held_ = state.has_radio;
    atis_held_ = state.has_atis;
    ai_held_ = state.has_ai;
    startup_pending_ = true;
    Save();
    Log("штатный ATC прошлого запуска восстановлен не весь, повтор");
}

void StockAtc::Poll(double monotonic_s) {
    if (!startup_pending_) {
        if (want_mute_) {
            const bool before_radio = radio_held_;
            const bool before_atis = atis_held_;
            RememberFromSim();
            if (radio_held_ && !before_radio) {
                WriteRadio(0.f);
            }
            if (atis_held_ && !before_atis) {
                WriteAtis(0);
            }
            if (radio_held_ != before_radio || atis_held_ != before_atis) {
                Save();
            }
        }
        return;
    }
    if (last_retry_s_ >= 0.0 && monotonic_s - last_retry_s_ < 1.0) {
        return;
    }
    last_retry_s_ = monotonic_s;
    FileState state;
    state.has_radio = radio_held_;
    state.radio = radio_value_;
    state.has_atis = atis_held_;
    state.atis = atis_value_;
    state.has_ai = ai_held_;
    state.ai_active = ai_active_;
    if (!ApplyFileToSim(state)) {
        radio_held_ = state.has_radio;
        atis_held_ = state.has_atis;
        ai_held_ = state.has_ai;
        Save();
        return;
    }
    radio_held_ = false;
    atis_held_ = false;
    ai_held_ = false;
    startup_pending_ = false;
    RemoveRestoreFile();
    Log("штатный ATC восстановлен после прошлого запуска");
}

void StockAtc::SetMute(bool mute) {
    if (mute && want_mute_ && (radio_held_ || radio_ref_ == nullptr) &&
        (atis_held_ || atis_ref_ == nullptr)) {
        return;
    }
    if (!mute && !want_mute_ && !radio_held_ && !atis_held_) {
        return;
    }
    want_mute_ = mute;
    if (!mute) {
        bool restored = false;
        if (radio_held_ && WriteRadio(radio_value_)) {
            radio_held_ = false;
            restored = true;
        }
        if (atis_held_ && WriteAtis(atis_value_)) {
            atis_held_ = false;
            restored = true;
        }
        if (restored) {
            Log("громкость радио и ATIS возвращены");
        }
        Save();
        return;
    }
    startup_pending_ = false;
    const bool had_radio = radio_held_;
    const bool had_atis = atis_held_;
    RememberFromSim();
    bool changed = false;
    if (radio_held_ && WriteRadio(0.f)) {
        changed = true;
    }
    if (atis_held_ && WriteAtis(0)) {
        changed = true;
    }
    if ((radio_held_ && !had_radio) || (atis_held_ && !had_atis) || changed) {
        Save();
    }
    if (changed && (!had_radio || !had_atis)) {
        Log("штатный ATC приглушён, исходные значения сохранены");
    }
}

void StockAtc::HoldAi() {
    ai_locked_ = true;
}

void StockAtc::NoteBeforeXpmpEnable() {
    HoldAi();
    if (ai_held_) {
        return;
    }
    int active = 1;
    if (!ReadAi(active)) {
        return;
    }
    ai_active_ = active;
    ai_held_ = true;
    startup_pending_ = false;
    Save();
    const int ai = active > 0 ? active - 1 : 0;
    Log("число AI Laminar до захвата TCAS: " + std::to_string(ai));
}

void StockAtc::EndSession() {
    // Сначала снимаем запрет: число AI пишется уже после XPMPMultiplayerDisable.
    ai_locked_ = false;
    const bool owed = want_mute_ || radio_held_ || atis_held_ || ai_held_ || startup_pending_;
    want_mute_ = false;
    startup_pending_ = false;
    if (!owed) {
        return;
    }
    if (radio_held_) {
        if (WriteRadio(radio_value_)) {
            radio_held_ = false;
        }
    }
    if (atis_held_) {
        if (WriteAtis(atis_value_)) {
            atis_held_ = false;
        }
    }
    if (ai_held_) {
        if (WriteAi(ai_active_)) {
            ai_held_ = false;
            Log("число AI Laminar возвращено");
        } else {
            Log("число AI Laminar не возвращено: слоты заняты, файл оставлен");
        }
    }
    if (!radio_held_ && !atis_held_ && !ai_held_) {
        RemoveRestoreFile();
        Log("штатный ATC восстановлен");
        return;
    }
    startup_pending_ = true;
    last_retry_s_ = -1.0;
    Save();
}

}  // namespace ruatc
