// Разбор ru-atc-traffic.cfg без X-Plane: так его можно гонять в CTest.
// Старый ru-atc-traffic.ini — тот же формат, только csl_path.
// Самолёты и сеть сюда не входят.

#pragma once

#include <string>

namespace ruatc {

std::string DirName(const std::string& path);
std::string BaseName(const std::string& path);
std::string Join(const std::string& dir, const std::string& leaf);

// Последний ключ csl_path побеждает. Пустое значение — путь не задан.
// Относительный путь считается от root. Файл в кодировке UTF-8, BOM в начале допустим.
// seen, если не null, говорит, был ли ключ в тексте. Пустое значение — ключ всё равно был.
std::string CslPathFromIniText(const std::string& text, const std::string& root, bool* seen = nullptr);

// missing выставляется, если файл не открылся. Пустой, но существующий файл — не missing.
std::string ReadCslPathFile(const std::string& iniPath,
                            const std::string& root,
                            bool* missing,
                            bool* seen = nullptr);

// listen_port из ru-atc-traffic.cfg. Нет ключа или число вне 1…65535 — порт 16420.
struct ListenPortParse {
    int port = 16420;
    bool used_default = true;
    std::string reason;
};

ListenPortParse ListenPortFromText(const std::string& text);
ListenPortParse ReadListenPortFile(const std::string& path, bool* missing);

}  // namespace ruatc
