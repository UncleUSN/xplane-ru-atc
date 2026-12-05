// Штатный ATC Laminar: громкость COM, ATIS и число AI.
//
// Dataref сверены с DataRefs.txt X-Plane 12 (список 1208, 16 августа 2023;
// те же имена в публичных списках 12.10):
//   sim/operation/sound/radio_volume_ratio  float  y  0..1
//   sim/atc/atis_enabled                    int    y  boolean
// Записываемого dataref «сколько AI-бортов» в этих списках нет.
// Число читает XPLMCountAircraft (вместе с самолётом пользователя)
// и пишет XPLMSetActiveAircraftCount. Вызов требует владения слотами.
// XPMP2 3.7 в XPMPMultiplayerEnable ставит число в 1 и при
// XPMPMultiplayerDisable оставляет 1. Поэтому исходное число
// запоминается до включения XPMP2 и возвращается после отдачи слотов.

#pragma once

#include <string>

namespace ruatc {

class StockAtc {
public:
    void Bind(std::string plugin_root);

    // Файл прошлого запуска: вернуть значения, пока сим ещё не наш.
    void Recover();

    // Повтор восстановления, если dataref или слоты были заняты. Не чаще раза в секунду.
    void Poll(double monotonic_s);

    // true — приглушить радио и ATIS. false — вернуть их сразу.
    // Число AI от флага не зависит: его меняет захват TCAS, и мы его возвращаем.
    void SetMute(bool mute);

    // Слоты запросили или уже наши. Пока висит этот запрет,
    // XPLMSetActiveAircraftCount не вызывается: ни чужие борта, ни XPMP2.
    void HoldAi();

    // Вызвать, уже владея слотами, до XPMPMultiplayerEnable.
    void NoteBeforeXpmpEnable();

    // Сессия кончилась: звук, ATIS и, если слоты свободны, число AI.
    void EndSession();

    bool wants_mute() const { return want_mute_; }

private:
    struct FileState {
        bool has_radio = false;
        float radio = 1.f;
        bool has_atis = false;
        int atis = 1;
        bool has_ai = false;
        int ai_active = 1;

        bool any() const { return has_radio || has_atis || has_ai; }
    };

    bool ReadFile(FileState& out) const;
    bool WriteFile(const FileState& state) const;
    // Не DeleteFile: на Windows это макрос WinAPI и ломает MSVC.
    void RemoveRestoreFile() const;
    std::string FilePath() const;

    bool WriteRadio(float value) const;
    bool WriteAtis(int value) const;
    bool ReadRadio(float& value) const;
    bool ReadAtis(int& value) const;
    // true — число записано. false — слоты у другого плагина, файл остаётся.
    bool WriteAi(int active) const;
    bool ReadAi(int& active) const;

    void RememberFromSim();
    void Save();
    bool ApplyFileToSim(FileState& state);
    void Log(const std::string& text) const;

    std::string root_;
    void* radio_ref_ = nullptr;
    void* atis_ref_ = nullptr;
    bool want_mute_ = false;
    bool radio_held_ = false;
    float radio_value_ = 1.f;
    bool atis_held_ = false;
    int atis_value_ = 1;
    bool ai_held_ = false;
    int ai_active_ = 1;
    bool startup_pending_ = false;
    // true с момента запроса слотов до EndSession. WriteAi в это время молчит.
    bool ai_locked_ = false;
    double last_retry_s_ = -1.0;
};

}  // namespace ruatc
