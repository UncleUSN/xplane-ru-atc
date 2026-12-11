#include "ini_config.h"

#include <filesystem>
#include <fstream>
#include <iostream>
#include <stdexcept>
#include <string>

#if defined(_WIN32)
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#endif

namespace fs = std::filesystem;

namespace {

int gFailed = 0;

void ExpectEq(const std::string& got, const std::string& want, const char* name) {
    if (got != want) {
        std::cerr << "FAIL " << name << "\n  got:  [" << got << "]\n  want: ["
                  << want << "]\n";
        ++gFailed;
    }
}

void Expect(bool cond, const char* name) {
    if (!cond) {
        std::cerr << "FAIL " << name << "\n";
        ++gFailed;
    }
}

fs::path PathFromUtf8(const std::string& utf8) {
#if defined(_WIN32)
    if (utf8.empty()) {
        return {};
    }
    const int size = MultiByteToWideChar(
        CP_UTF8, MB_ERR_INVALID_CHARS, utf8.data(),
        static_cast<int>(utf8.size()), nullptr, 0);
    if (size <= 0) {
        return fs::path(utf8);
    }
    std::wstring wide(static_cast<std::size_t>(size), L'\0');
    MultiByteToWideChar(
        CP_UTF8, MB_ERR_INVALID_CHARS, utf8.data(),
        static_cast<int>(utf8.size()), wide.data(), size);
    return fs::path(wide);
#else
    return fs::path(utf8);
#endif
}

std::string PathToUtf8(const fs::path& path) {
#if defined(_WIN32)
    const std::wstring wide = path.wstring();
    if (wide.empty()) {
        return {};
    }
    const int size = WideCharToMultiByte(
        CP_UTF8, 0, wide.data(), static_cast<int>(wide.size()), nullptr, 0,
        nullptr, nullptr);
    if (size <= 0) {
        return {};
    }
    std::string utf8(static_cast<std::size_t>(size), '\0');
    WideCharToMultiByte(
        CP_UTF8, 0, wide.data(), static_cast<int>(wide.size()), utf8.data(),
        size, nullptr, nullptr);
    return utf8;
#else
    return path.string();
#endif
}

void WriteUtf8File(const fs::path& path, const std::string& text) {
    std::ofstream output(path, std::ios::binary);
    if (!output) {
        throw std::runtime_error("не удалось записать " + PathToUtf8(path));
    }
    output << text;
}

}  // namespace

int main() {
    const std::string root = "C:\\Games\\X-Plane 12\\Resources\\plugins\\ru-atc-traffic";

    ExpectEq(ruatc::CslPathFromIniText("", root), "", "empty file");
    ExpectEq(ruatc::CslPathFromIniText("# only comment\n\n; also\n", root), "",
             "comments only");
    ExpectEq(ruatc::CslPathFromIniText("csl_path=\n", root), "", "empty value");
    ExpectEq(ruatc::CslPathFromIniText("csl_path=\"\"\n", root), "", "empty quotes");

    ExpectEq(ruatc::CslPathFromIniText(
                 "csl_path=C:\\X-Plane 12\\Resources\\plugins\\XLIVCSL\n", root),
             "C:\\X-Plane 12\\Resources\\plugins\\XLIVCSL", "spaces unquoted");
    ExpectEq(ruatc::CslPathFromIniText(
                 "csl_path=\"C:\\X-Plane 12\\Resources\\plugins\\XLIVCSL\"\n", root),
             "C:\\X-Plane 12\\Resources\\plugins\\XLIVCSL", "spaces quoted");
    ExpectEq(ruatc::CslPathFromIniText("  csl_path  =  packs/csL  \n", root),
             root + "\\packs/csL", "trim and relative");
    ExpectEq(ruatc::CslPathFromIniText("csl_path=/tmp/my csl\n", "/opt/plugin"),
             "/tmp/my csl", "unix absolute with spaces");
    ExpectEq(ruatc::CslPathFromIniText("csl_path=\\\\server\\share\\csl\n", root),
             "\\\\server\\share\\csl", "unc");
    ExpectEq(ruatc::CslPathFromIniText("other=1\ncsl_path=models\n", "/opt/plugin"),
             "/opt/plugin/models", "ignore other keys");

    ExpectEq(ruatc::CslPathFromIniText("csl_path=\ncsl_path=models\n", "/opt/plugin"),
             "/opt/plugin/models", "last key wins");
    ExpectEq(ruatc::CslPathFromIniText("csl_path=models\ncsl_path=\n", "/opt/plugin"),
             "", "last empty clears");

    const std::string bom = std::string("\xEF\xBB\xBF") + "csl_path=models\r\n";
    ExpectEq(ruatc::CslPathFromIniText(bom, "/opt/plugin"), "/opt/plugin/models",
             "bom and crlf");

    const std::string cyrillic = "csl_path=D:\\\xD0\x98\xD0\xB3\xD1\x80\xD1\x8B\\CSL\n";
    ExpectEq(ruatc::CslPathFromIniText(cyrillic, root),
             "D:\\\xD0\x98\xD0\xB3\xD1\x80\xD1\x8B\\CSL", "cyrillic value kept");

    ExpectEq(ruatc::CslPathFromIniText("csl_path=sub\n", root + "\\"),
             root + "\\sub", "root already has separator");

    bool missing = false;
    ExpectEq(ruatc::ReadCslPathFile(
                 PathToUtf8(fs::temp_directory_path() / "ru-atc-ini-missing-no-such.ini"),
                 root, &missing),
             "", "missing file path");
    Expect(missing, "missing file flag");

    const fs::path dir =
        fs::temp_directory_path() / "ru-atc-ini-test" / "X-Plane 12" /
        PathFromUtf8("\xD0\xBF\xD0\xB0\xD0\xBF\xD0\xBA\xD0\xB0");
    fs::remove_all(fs::temp_directory_path() / "ru-atc-ini-test");
    fs::create_directories(dir);
    const fs::path ini = dir / "ru-atc-traffic.ini";
    WriteUtf8File(ini, "csl_path=\ncsl_path=\"my csl\"\n");
    missing = true;
    const std::string fromFile =
        ruatc::ReadCslPathFile(PathToUtf8(ini), PathToUtf8(dir), &missing);
    Expect(!missing, "unicode directory opened");
    ExpectEq(fromFile, PathToUtf8(dir / "my csl"), "unicode directory and spaces");

    bool seen = false;
    ExpectEq(ruatc::CslPathFromIniText("listen_port=16421\ncsl_path=packs\n", "/opt/plugin", &seen),
             "/opt/plugin/packs", "cfg carries csl_path");
    Expect(seen, "csl_path key seen in cfg");
    seen = true;
    ExpectEq(ruatc::CslPathFromIniText("listen_port=16420\n", "/opt/plugin", &seen), "",
             "port-only cfg has no csl key");
    Expect(!seen, "missing csl key is not seen");
    auto both = ruatc::ListenPortFromText("listen_port=16421\ncsl_path=packs\n");
    Expect(both.port == 16421 && !both.used_default, "cfg port ignores csl_path");

#ifdef RU_ATC_INI_SAMPLE
    missing = true;
    const std::string sample =
        ruatc::ReadCslPathFile(RU_ATC_INI_SAMPLE, root, &missing);
    Expect(!missing, "shipped ini opens");
    ExpectEq(sample, "", "shipped ini has empty csl_path");
#else
    Expect(false, "RU_ATC_INI_SAMPLE is set");
#endif

    if (gFailed != 0) {
        std::cerr << gFailed << " failed\n";
        return 1;
    }
    std::cout << "ini_config ok\n";
    return 0;
}
