#include "ini_config.h"

#include <cctype>
#include <fstream>
#include <sstream>
#include <string>

#if defined(_WIN32)
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#endif

namespace ruatc {
namespace {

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

std::string StripUtf8Bom(const std::string& text) {
    if (text.size() >= 3 &&
        static_cast<unsigned char>(text[0]) == 0xEF &&
        static_cast<unsigned char>(text[1]) == 0xBB &&
        static_cast<unsigned char>(text[2]) == 0xBF) {
        return text.substr(3);
    }
    return text;
}

std::string Unquote(const std::string& value) {
    if (value.size() >= 2 && value.front() == '"' && value.back() == '"') {
        return Trim(value.substr(1, value.size() - 2));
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
    MultiByteToWideChar(
        CP_UTF8, MB_ERR_INVALID_CHARS, utf8.data(),
        static_cast<int>(utf8.size()), wide.data(), size);
    return wide;
}
#endif

std::ifstream OpenUtf8(const std::string& path) {
#if defined(_WIN32)
    const std::wstring wide = Utf8ToWide(path);
    if (!wide.empty()) {
        return std::ifstream(wide.c_str());
    }
#endif
    return std::ifstream(path.c_str());
}

}  // namespace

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

std::string CslPathFromIniText(const std::string& text, const std::string& root, bool* seen) {
    if (seen != nullptr) {
        *seen = false;
    }
    const std::string body = StripUtf8Bom(text);
    std::string chosen;
    bool found = false;
    std::string line;
    for (std::size_t i = 0; i <= body.size(); ++i) {
        const bool end = i == body.size() || body[i] == '\n';
        if (!end) {
            line.push_back(body[i]);
            continue;
        }
        if (!line.empty() && line.back() == '\r') {
            line.pop_back();
        }
        const std::string trimmed = Trim(line);
        line.clear();
        if (trimmed.empty() || trimmed[0] == '#' || trimmed[0] == ';') {
            continue;
        }
        const std::size_t eq = trimmed.find('=');
        if (eq == std::string::npos) {
            continue;
        }
        const std::string key = Trim(trimmed.substr(0, eq));
        if (key != "csl_path") {
            continue;
        }
        const std::string value = Unquote(Trim(trimmed.substr(eq + 1)));
        found = true;
        if (seen != nullptr) {
            *seen = true;
        }
        if (value.empty() || IsAbsolute(value)) {
            chosen = value;
        } else {
            chosen = Join(root, value);
        }
    }
    if (!found) {
        return {};
    }
    return chosen;
}

ListenPortParse ListenPortFromText(const std::string& text) {
    const std::string body = StripUtf8Bom(text);
    bool seen = false;
    std::string chosen;
    std::string line;
    for (std::size_t i = 0; i <= body.size(); ++i) {
        const bool end = i == body.size() || body[i] == '\n';
        if (!end) {
            line.push_back(body[i]);
            continue;
        }
        if (!line.empty() && line.back() == '\r') {
            line.pop_back();
        }
        const std::string trimmed = Trim(line);
        line.clear();
        if (trimmed.empty() || trimmed[0] == '#') {
            continue;
        }
        const std::size_t eq = trimmed.find('=');
        if (eq == std::string::npos) {
            continue;
        }
        if (Trim(trimmed.substr(0, eq)) != "listen_port") {
            continue;
        }
        seen = true;
        chosen = Trim(trimmed.substr(eq + 1));
    }
    ListenPortParse result;
    if (!seen) {
        result.reason = "нет ключа listen_port";
        return result;
    }
    if (chosen.empty()) {
        result.reason = "listen_port пуст";
        return result;
    }
    for (char ch : chosen) {
        if (ch < '0' || ch > '9') {
            result.reason = "listen_port не число";
            return result;
        }
    }
    // Ведущие нули допустимы. Длиннее пяти цифр в диапазон 65535 уже не входит.
    if (chosen.size() > 5) {
        result.reason = "listen_port вне 1…65535";
        return result;
    }
    int value = 0;
    for (char ch : chosen) {
        value = value * 10 + (ch - '0');
    }
    if (value < 1 || value > 65535) {
        result.reason = "listen_port вне 1…65535";
        return result;
    }
    result.port = value;
    result.used_default = false;
    return result;
}

ListenPortParse ReadListenPortFile(const std::string& path, bool* missing) {
    std::ifstream input = OpenUtf8(path);
    if (!input) {
        if (missing != nullptr) {
            *missing = true;
        }
        ListenPortParse result;
        result.reason = "нет файла " + path;
        return result;
    }
    if (missing != nullptr) {
        *missing = false;
    }
    std::ostringstream buffer;
    buffer << input.rdbuf();
    return ListenPortFromText(buffer.str());
}

std::string ReadCslPathFile(const std::string& iniPath,
                            const std::string& root,
                            bool* missing,
                            bool* seen) {
    if (seen != nullptr) {
        *seen = false;
    }
    std::ifstream input = OpenUtf8(iniPath);
    if (!input) {
        if (missing != nullptr) {
            *missing = true;
        }
        return {};
    }
    if (missing != nullptr) {
        *missing = false;
    }
    std::ostringstream buffer;
    buffer << input.rdbuf();
    return CslPathFromIniText(buffer.str(), root, seen);
}

}  // namespace ruatc
