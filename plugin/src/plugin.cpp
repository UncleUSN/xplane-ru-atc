// Каркас плагина: загрузка, лог, инициализация XPMP2 и чтение пути CSL.
// Самолёты, захват TCAS и UDP-протокол сюда не входят.

#include "XPLMPlugin.h"
#include "XPLMUtilities.h"

#include "XPMPMultiplayer.h"

#include <cctype>
#include <cstdio>
#include <fstream>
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

std::string Trim(const std::string& text) {
    std::size_t begin = 0;
    while (begin < text.size() &&
           std::isspace(static_cast<unsigned char>(text[begin]))) {
        ++begin;
    }
    std::size_t end = text.size();
    while (end > begin &&
           std::isspace(static_cast<unsigned char>(text[end - 1]))) {
        --end;
    }
    return text.substr(begin, end - begin);
}

std::string DirName(const std::string& path) {
    const std::size_t slash = path.find_last_of("/\\");
    if (slash == std::string::npos) {
        return ".";
    }
    if (slash == 0) {
        return path.substr(0, 1);
    }
    return path.substr(0, slash);
}

std::string BaseName(const std::string& path) {
    const std::size_t slash = path.find_last_of("/\\");
    if (slash == std::string::npos) {
        return path;
    }
    return path.substr(slash + 1);
}

std::string Join(const std::string& dir, const std::string& leaf) {
    if (dir.empty()) {
        return leaf;
    }
    if (leaf.empty()) {
        return dir;
    }
    const char last = dir.back();
    if (last == '/' || last == '\\') {
        return dir + leaf;
    }
    const char sep = dir.find('\\') != std::string::npos ? '\\' : '/';
    return dir + sep + leaf;
}

bool IsAbsolute(const std::string& path) {
    if (path.empty()) {
        return false;
    }
    if (path[0] == '/' || path[0] == '\\') {
        return true;
    }
    return path.size() >= 3 &&
           std::isalpha(static_cast<unsigned char>(path[0])) && path[1] == ':' &&
           (path[2] == '\\' || path[2] == '/');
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
    const std::string binDir = DirName(file);
    const std::string binName = BaseName(binDir);
    if (binName == "win_x64" || binName == "lin_x64" || binName == "mac_x64" ||
        binName == "64") {
        return DirName(binDir);
    }
    return binDir;
}

// Заглушка настроек XPMP2: все ключи остаются со значениями библиотеки.
int PrefsCallback(const char* /*section*/, const char* /*key*/, int defaultValue) {
    return defaultValue;
}

// Пустая строка — ключ не задан. Относительный путь считается от каталога плагина.
std::string ReadCslPath(const std::string& root) {
    const std::string iniPath = Join(root, kIniName);
    std::ifstream input(iniPath.c_str());
    if (!input) {
        Log("нет файла " + iniPath + ", csl_path пуст");
        return {};
    }

    std::string line;
    while (std::getline(input, line)) {
        if (!line.empty() && line.back() == '\r') {
            line.pop_back();
        }
        const std::string trimmed = Trim(line);
        if (trimmed.empty() || trimmed[0] == '#' || trimmed[0] == ';') {
            continue;
        }
        const std::size_t eq = trimmed.find('=');
        if (eq == std::string::npos) {
            continue;
        }
        const std::string key = Trim(trimmed.substr(0, eq));
        std::string value = Trim(trimmed.substr(eq + 1));
        if (value.size() >= 2 && value.front() == '"' && value.back() == '"') {
            value = value.substr(1, value.size() - 2);
        }
        if (key != "csl_path") {
            continue;
        }
        if (value.empty() || IsAbsolute(value)) {
            return value;
        }
        return Join(root, value);
    }
    return {};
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
    const std::string resources = Join(root, "Resources");
    Log("инициализация XPMP2, ресурсы " + resources);

    const char* error = XPMPMultiplayerInit(
        kLogPrefix, resources.c_str(), PrefsCallback, kDefaultIcao, kLogPrefix);
    if (error != nullptr && error[0] != '\0') {
        Log(std::string("XPMP2 не инициализирован: ") + error);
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
