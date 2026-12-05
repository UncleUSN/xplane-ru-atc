// Восстановление штатного ATC без симулятора: файл, повторный mute,
// чужой владелец слотов и запрет XPLMSetActiveAircraftCount, пока слоты наши.

#include "stock_atc.h"
#include "xplm_stub_control.h"
#include "XPLMDefs.h"

#include <cmath>
#include <filesystem>
#include <iostream>
#include <string>

namespace {

int g_failed = 0;

void Expect(bool ok, const char* text) {
    if (ok) {
        return;
    }
    std::cerr << "FAIL " << text << "\n";
    ++g_failed;
}

bool Near(float value, float want) {
    return std::fabs(value - want) < 1e-4f;
}

std::filesystem::path MakeDir(const std::filesystem::path& path) {
    std::filesystem::create_directories(path);
    return path;
}

}  // namespace

int main() {
    const auto root = std::filesystem::temp_directory_path() / "ru-atc-stock-atc-test";
    std::filesystem::remove_all(root);
    const auto plugin_dir = MakeDir(root / "ru-atc-traffic");

    StubReset();
    StubSetRadio(0.65f);
    StubSetAtis(1);
    StubSetAircraft(20, 4, XPLM_NO_PLUGIN_ID);
    {
        ruatc::StockAtc atc;
        atc.Bind(plugin_dir.string());
        atc.SetMute(true);
        Expect(Near(StubRadio(), 0.f), "mute radio");
        Expect(StubAtis() == 0, "mute atis");
        Expect(StubActive() == 4, "mute does not touch ai");
        Expect(StubSetCountCalls() == 0, "mute does not call SetActiveAircraftCount");
        StubSetRadio(0.f);
        atc.SetMute(true);
        Expect(std::filesystem::exists(plugin_dir / "stock_atc.restore"), "restore file");
    }
    {
        StubSetRadio(0.f);
        StubSetAtis(0);
        ruatc::StockAtc again;
        again.Bind(plugin_dir.string());
        again.Recover();
        Expect(Near(StubRadio(), 0.65f), "crash recover radio, not the muted zero");
        Expect(StubAtis() == 1, "crash recover atis");
        Expect(!std::filesystem::exists(plugin_dir / "stock_atc.restore"), "file removed after recover");
        StubSetRadio(0.2f);
        again.Recover();
        Expect(Near(StubRadio(), 0.2f), "second recover does not rewrite a user value");
    }

    const auto held = MakeDir(root / "held");
    StubReset();
    StubSetRadio(0.4f);
    StubSetAtis(0);
    StubSetAircraft(20, 6, 42);
    {
        ruatc::StockAtc atc;
        atc.Bind(held.string());
        atc.SetMute(false);
        atc.NoteBeforeXpmpEnable();
        Expect(Near(StubRadio(), 0.4f), "leave keeps radio");
        Expect(StubAtis() == 0, "leave keeps atis");
        Expect(StubSetCountCalls() == 0, "leave does not set ai count");
        StubSetAircraft(20, 1, 42);
        atc.Poll(1.0);
        atc.Poll(3.0);
        Expect(StubSetCountCalls() == 0, "poll while we hold slots does not set ai count");
        Expect(StubActive() == 1, "xpmp count stays until session ends");
        atc.EndSession();
        Expect(StubSetCountCalls() == 1, "exit restores ai once");
        Expect(StubLastSetCount() == 6, "restored count is the original");
        Expect(StubActive() == 6, "ai count after exit");
        StubSetRadio(0.15f);
        StubResetCalls();
        atc.EndSession();
        Expect(StubSetCountCalls() == 0, "second exit does not restore again");
        Expect(Near(StubRadio(), 0.15f), "second exit leaves the new radio");
    }

    const auto foreign = MakeDir(root / "foreign");
    StubReset();
    StubSetRadio(0.8f);
    StubSetAtis(1);
    StubSetAircraft(20, 4, 42);
    {
        ruatc::StockAtc atc;
        atc.Bind(foreign.string());
        atc.SetMute(true);
        atc.NoteBeforeXpmpEnable();
    }
    StubSetRadio(0.f);
    StubSetAtis(0);
    StubSetAircraft(20, 9, 7);
    StubResetCalls();
    {
        ruatc::StockAtc atc;
        atc.Bind(foreign.string());
        atc.Recover();
        Expect(Near(StubRadio(), 0.8f), "radio restored while ai slots are foreign");
        Expect(StubSetCountCalls() == 0, "recover does not set ai while LiveTraffic owns slots");
        Expect(StubAcquireCalls() == 0, "recover does not acquire foreign slots");
        Expect(StubActive() == 9, "foreign ai count unchanged");
        StubSetAircraft(20, 1, 42);
        atc.NoteBeforeXpmpEnable();
        atc.Poll(1.0);
        atc.Poll(2.5);
        Expect(StubSetCountCalls() == 0, "held session does not write the saved ai count over xpmp");
        Expect(StubActive() == 1, "xpmp count not overwritten mid-session");
        StubSetAircraft(20, 9, 7);
        atc.EndSession();
        Expect(StubSetCountCalls() == 0, "exit does not set ai while slots are still foreign");
        Expect(StubAcquireCalls() == 0, "exit does not acquire foreign slots");
        Expect(std::filesystem::exists(foreign / "stock_atc.restore"), "file kept until slots are free");
        StubSetAircraft(20, 9, XPLM_NO_PLUGIN_ID);
        atc.Poll(4.0);
        Expect(StubLastSetCount() == 4, "ai restored once slots are free");
        Expect(StubController() == XPLM_NO_PLUGIN_ID, "restore releases the slots it briefly took");
        Expect(!std::filesystem::exists(foreign / "stock_atc.restore"), "file removed after ai restore");
    }

    const auto cyr = MakeDir(root / "Шереметьево" / "ru-atc-traffic");
    StubReset();
    StubSetRadio(0.55f);
    StubSetAtis(1);
    StubSetAircraft(10, 3, XPLM_NO_PLUGIN_ID);
    {
        ruatc::StockAtc atc;
        atc.Bind(cyr.string());
        atc.SetMute(true);
        atc.EndSession();
        Expect(Near(StubRadio(), 0.55f), "cyrillic plugin dir restores radio");
        Expect(!std::filesystem::exists(cyr / "stock_atc.restore"), "cyrillic restore file removed");
    }
    {
        ruatc::StockAtc atc;
        atc.Bind((root / "нет-такой-папки-Иван" / "plugins").string());
        atc.SetMute(true);
        atc.Recover();
        atc.Poll(1.0);
        atc.EndSession();
        atc.HoldAi();
        atc.EndSession();
    }

    std::filesystem::remove_all(root);
    if (g_failed != 0) {
        std::cerr << g_failed << " failed\n";
        return 1;
    }
    std::cout << "stock_atc ok\n";
    return 0;
}
