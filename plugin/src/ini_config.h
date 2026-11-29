// Разбор ru-atc-traffic.ini без X-Plane: так его можно гонять в CTest.
// Самолёты и сеть сюда не входят.

#pragma once

#include <string>

namespace ruatc {

std::string DirName(const std::string& path);
std::string BaseName(const std::string& path);
std::string Join(const std::string& dir, const std::string& leaf);

// Последний ключ csl_path побеждает. Пустое значение — путь не задан.
// Относительный путь считается от root. Файл в кодировке UTF-8, BOM в начале допустим.
std::string CslPathFromIniText(const std::string& text, const std::string& root);

// missing выставляется, если файл не открылся. Пустой, но существующий файл — не missing.
std::string ReadCslPathFile(const std::string& iniPath,
                            const std::string& root,
                            bool* missing);

}  // namespace ruatc
