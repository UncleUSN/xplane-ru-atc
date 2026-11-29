// Каркас плагина: загрузка, лог, инициализация XPMP2 и чтение пути CSL.
// Самолёты, захват TCAS и UDP-протокол сюда не входят.

#include "ini_config.h"

#include "XPLMPlugin.h"
#include "XPLMUtilities.h"

#include "XPMPMultiplayer.h"

#include <cstdio>
#include <string>

namespace {

constexpr const char* kLogPrefix = "RU ATC Traffic";
constexpr const char* kSignature = "ru.atc.traffic";
constexpr const char* kDescription =
    "Скелет AI-трафика RU ATC: XPMP2 без бортов и без UDP.";
constexpr const char* kDefaultIcao = "B738";
constexpr const char* kIniName = "ru-atc-traffic.ini";

bool gXpmpReady = false;

void Log(const std::string& text) {
    const std::string line = std::string(kLogPrefix) + ": " + text + "\n";
    XPLMDebugString(line.c_str());
}

// Каталог плагина: родитель win_x64 / lin_x64 / mac_x64 / 64.
std::string PluginRoot() {
    char filePath[256] = {};
    XPLMGetPluginInfo(XPLMGetMyID(), nullptr, filePath, nullptr, nullptr);
    const std::string file(filePath);
    if (file.empty()) {
        Log("XPLMGetPluginInfo не вернул путь к .xpl");
        return {};
    }
    const std::string binDir = ruatc::DirName(file);
    const std::string binName = ruatc::BaseName(binDir);
    if (binName == "win_x64" || binName == "lin_x64" || binName == "mac_x64" ||
        binName == "64") {
        return ruatc::DirName(binDir);
    }
    return binDir;
}

// Заглушка настроек XPMP2: все ключи остаются со значениями библиотеки.
int PrefsCallback(const char* /*section*/, const char* /*key*/, int defaultValue) {
    return defaultValue;
}

// Пустая строка — ключ не задан. Относительный путь считается от каталога плагина.
// Если ключ записан несколько раз, берётся последнее значение.
std::string ReadCslPath(const std::string& root) {
    const std::string iniPath = ruatc::Join(root, kIniName);
    bool missing = false;
    const std::string path = ruatc::ReadCslPathFile(iniPath, root, &missing);
    if (missing) {
        Log("нет файла " + iniPath + ", csl_path пуст");
    }
    return path;
}

void LoadCsl(const std::string& root) {
    const std::string path = ReadCslPath(root);
    if (path.empty()) {
        Log("путь CSL не задан (" + std::string(kIniName) + ", ключ csl_path)");
        return;
    }
    Log("чтение CSL из " + path);
    const char* error = XPMPLoadCSLPackage(path.c_str());
    if (error != nullptr && error[0] != '\0') {
        Log(std::string("CSL не загружен: ") + error);
        return;
    }
    Log("CSL прочитан");
}

}  // namespace

PLUGIN_API int XPluginStart(char* outName, char* outSig, char* outDesc) {
    if (outName != nullptr) {
        std::snprintf(outName, 256, "%s", kLogPrefix);
    }
    if (outSig != nullptr) {
        std::snprintf(outSig, 256, "%s", kSignature);
    }
    if (outDesc != nullptr) {
        std::snprintf(outDesc, 256, "%s", kDescription);
    }
    Log("плагин загружен");
    return 1;
}

PLUGIN_API void XPluginStop(void) {
    if (gXpmpReady) {
        XPMPMultiplayerCleanup();
        gXpmpReady = false;
    }
    Log("плагин выгружен");
}

PLUGIN_API int XPluginEnable(void) {
    if (gXpmpReady) {
        return 1;
    }

    const std::string root = PluginRoot();
    const std::string resources = ruatc::Join(root, "Resources");
    Log("инициализация XPMP2, ресурсы " + resources);

    const char* error = XPMPMultiplayerInit(
        kLogPrefix, resources.c_str(), PrefsCallback, kDefaultIcao, kLogPrefix);
    if (error != nullptr && error[0] != '\0') {
        Log(std::string("XPMP2 не инициализирован: ") + error);
        // Init мог уже поставить flight loop (ошибка related.txt / Doc8643
        // случается после CSLModelsInit). Cleanup до этих вызовов тоже безопасен:
        // несозданные объекты не трогает, чужой draw callback просто не находит.
        XPMPMultiplayerCleanup();
        return 0;
    }

    gXpmpReady = true;
    LoadCsl(root);
    Log("TCAS не захватывается, борта не создаются");
    return 1;
}

PLUGIN_API void XPluginDisable(void) {
    if (!gXpmpReady) {
        return;
    }
    XPMPMultiplayerCleanup();
    gXpmpReady = false;
    Log("XPMP2 остановлен");
}

PLUGIN_API void XPluginReceiveMessage(XPLMPluginID inFrom, int inMsg, void* inParam) {
    (void)inFrom;
    (void)inMsg;
    (void)inParam;
}
