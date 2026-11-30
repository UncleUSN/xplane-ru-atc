#include "csl_scan.h"

#include <cstdint>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <string>
#include <vector>

namespace fs = std::filesystem;

namespace {

int gFailed = 0;

void Expect(bool cond, const char* name) {
    if (!cond) {
        std::cerr << "FAIL " << name << "\n";
        ++gFailed;
    }
}

void ExpectEq(const std::string& got, const std::string& want, const char* name) {
    if (got != want) {
        std::cerr << "FAIL " << name << "\n  got:  [" << got << "]\n  want: [" << want << "]\n";
        ++gFailed;
    }
}

void WriteFile(const fs::path& path, const std::string& body) {
    fs::create_directories(path.parent_path());
    std::ofstream out(path, std::ios::binary);
    out << body;
    if (!out) {
        throw std::runtime_error("не записан " + path.generic_string());
    }
}

std::string ReadFile(const fs::path& path) {
    std::ifstream in(path, std::ios::binary);
    return std::string(std::istreambuf_iterator<char>(in), std::istreambuf_iterator<char>());
}

std::vector<std::string> Names(const std::vector<ruatc::CslPackage>& packages) {
    std::vector<std::string> names;
    for (const auto& package : packages) {
        names.push_back(package.name);
    }
    return names;
}

const ruatc::CslPackage* FindName(const std::vector<ruatc::CslPackage>& packages, const std::string& name) {
    for (const auto& package : packages) {
        if (package.name == name) {
            return &package;
        }
    }
    return nullptr;
}

void TestDiscovery() {
    const fs::path root = fs::temp_directory_path() / "ru-atc-csl-scan";
    fs::remove_all(root);
    const fs::path plugin = root / "X-Plane" / "Resources" / "plugins" / "ru-atc-traffic";
    // Регистр csl и Resources/CSL на Linux отличается от имён в коде.
    const fs::path boeing = plugin / "CSL" / "BB_Boeing" / "xsb_aircraft.txt";
    const fs::path airbus = plugin / "CSL" / "BB_Airbus" / "xsb_aircraft.txt";
    const fs::path embraer = plugin / "CSL" / "vendor" / "BB_Embraer" / "xsb_aircraft.txt";
    const fs::path legacy = plugin / "resources" / "csl" / "Legacy" / "XSB_AIRCRAFT.TXT";
    const fs::path own_fallback = plugin / "fallback" / "xsb_aircraft.txt";
    const fs::path nested_fallback = plugin / "CSL" / "fallback" / "xsb_aircraft.txt";
    const fs::path live = root / "X-Plane" / "Resources" / "plugins" / "livetraffic" / "Resources" /
                          "CSL" / "BB_Live" / "xsb_aircraft.txt";
    const fs::path shipped = root / "X-Plane" / "Resources" / "plugins" / "livetraffic" / "Resources" /
                             "ShippedCSL" / "Ship" / "xsb_aircraft.txt";
    const fs::path xpilot = root / "X-Plane" / "Resources" / "plugins" / "xpilot" / "Resources" / "CSL" /
                            "BB_Boeing" / "xsb_aircraft.txt";
    const fs::path custom = root / "custom" / "MyPack" / "xsb_aircraft.txt";
    const fs::path too_deep = plugin / "CSL" / "a" / "b" / "c" / "d" / "e" / "Deep" / "xsb_aircraft.txt";
    const fs::path mid = plugin / "CSL" / "a" / "b" / "c" / "d" / "Mid" / "xsb_aircraft.txt";
    const std::string marker = "EXPORT_NAME test\nICAO B738\n";

    WriteFile(boeing, marker);
    WriteFile(airbus, "EXPORT_NAME airbus\nICAO A320\n");
    WriteFile(embraer, "ICAO E190\n");
    WriteFile(legacy, "ICAO B744\n");
    WriteFile(own_fallback, "ICAO ZZZZ\n");
    WriteFile(plugin / "fallback" / "generic.obj", "I\n800\nOBJ\n");
    WriteFile(nested_fallback, "ICAO ZZZZ\n");
    WriteFile(plugin / "CSL" / "not_a_package" / "readme.txt", "no index\n");
    WriteFile(live, "ICAO A320\n");
    WriteFile(shipped, "ICAO C172\n");
    WriteFile(xpilot, marker);
    WriteFile(custom, "ICAO A321\n");
    WriteFile(too_deep, "ICAO B738\n");
    WriteFile(mid, "ICAO E170\n");

    const auto before = fs::last_write_time(boeing);
    const std::string bytes = ReadFile(boeing);

    const std::string plugin_utf8 = plugin.generic_string();
    const std::string settings = (root / "custom").generic_string();
    const auto packages = ruatc::DiscoverCslPackages(plugin_utf8, settings);

    Expect(ReadFile(boeing) == bytes, "boeing file bytes unchanged");
    Expect(fs::last_write_time(boeing) == before, "boeing mtime unchanged");
    Expect(!fs::exists(plugin / "CSL" / "written-by-scan.txt"), "scan does not create files");

    const auto names = Names(packages);
    // Внутри каталога имена идут по алфавиту, поэтому ветка a/…/Mid раньше BB_*.
    const std::vector<std::string> want = {
        "Mid", "BB_Airbus", "BB_Boeing", "BB_Embraer", "Legacy", "MyPack", "BB_Live", "Ship",
        "BB_Boeing (xpilot)",
    };
    Expect(names == want, "package order");
    if (names != want) {
        std::cerr << "  names:";
        for (const auto& name : names) {
            std::cerr << " " << name;
        }
        std::cerr << "\n";
    }

    const auto* boeing_pkg = FindName(packages, "BB_Boeing");
    Expect(boeing_pkg != nullptr && boeing_pkg->origin == "plugin", "boeing origin");
    Expect(boeing_pkg != nullptr && boeing_pkg->path.find("BB_Boeing") != std::string::npos, "boeing path");
    Expect(boeing_pkg != nullptr && boeing_pkg->path.find('\\') == std::string::npos,
           "stored path keeps forward slashes");
    if (boeing_pkg != nullptr) {
        const std::string loader = ruatc::CslPathForLoader(boeing_pkg->path);
        Expect(!loader.empty() && loader.back() != '/' && loader.back() != '\\',
               "loader path has no trailing separator");
#if defined(_WIN32)
        Expect(loader.find('/') == std::string::npos, "loader path uses backslashes");
#else
        Expect(loader.find('\\') == std::string::npos, "loader path stays posix");
#endif
    }
    const auto* legacy_pkg = FindName(packages, "Legacy");
    Expect(legacy_pkg != nullptr && legacy_pkg->origin == "resources", "legacy origin");
    const auto* custom_pkg = FindName(packages, "MyPack");
    Expect(custom_pkg != nullptr && custom_pkg->origin == "settings", "settings origin");
    const auto* live_pkg = FindName(packages, "BB_Live");
    Expect(live_pkg != nullptr && live_pkg->origin == "livetraffic", "livetraffic origin");
    const auto* ship_pkg = FindName(packages, "Ship");
    Expect(ship_pkg != nullptr && ship_pkg->origin == "livetraffic", "shipped origin");
    const auto* dup = FindName(packages, "BB_Boeing (xpilot)");
    Expect(dup != nullptr && dup->origin == "xpilot", "xpilot duplicate name");
    Expect(FindName(packages, "Deep") == nullptr, "sixth level is not a package");
    Expect(FindName(packages, "fallback") == nullptr, "fallback folder is not a package");
    Expect(FindName(packages, "not_a_package") == nullptr, "folder without index is not a package");

    const auto again = ruatc::DiscoverCslPackages(plugin_utf8, plugin.generic_string() + "/CSL");
    int boeing_count = 0;
    for (const auto& package : again) {
        if (package.name == "BB_Boeing") {
            ++boeing_count;
        }
    }
    Expect(boeing_count == 1, "settings path equal to csl is not loaded twice");

    const auto direct = ruatc::DiscoverCslPackages(plugin_utf8, (plugin / "CSL" / "BB_Airbus").generic_string());
    Expect(FindName(direct, "BB_Airbus") != nullptr, "settings path may be the package itself");

    const auto none = ruatc::DiscoverCslPackages((root / "empty-plugin").generic_string(), "");
    Expect(none.empty(), "missing folders yield no packages");

    fs::remove_all(root);
}

bool CaseSensitiveTree(const fs::path& dir) {
    const fs::path lower = dir / "casesens_a";
    const fs::path upper = dir / "casesens_A";
    fs::create_directories(lower);
    std::error_code error;
    fs::create_directories(upper);
    const fs::path canon_lower = fs::weakly_canonical(lower, error);
    const fs::path canon_upper = fs::weakly_canonical(upper, error);
    const bool distinct = !error && !canon_lower.empty() && canon_lower != canon_upper;
    fs::remove_all(lower, error);
    fs::remove_all(upper, error);
    return distinct;
}

void TestExactFolderWins() {
    const fs::path root = fs::temp_directory_path() / "ru-atc-csl-case";
    fs::remove_all(root);
    if (!CaseSensitiveTree(root)) {
        fs::remove_all(root);
        std::cout << "skip exact-folder test: filesystem folds case\n";
        return;
    }
    const fs::path plugin = root / "X-Plane" / "Resources" / "plugins" / "ru-atc-traffic";
    WriteFile(plugin / "csl" / "FromExact" / "xsb_aircraft.txt", "ICAO B738\n");
    WriteFile(plugin / "CSL" / "FromOther" / "xsb_aircraft.txt", "ICAO A320\n");
    const auto packages = ruatc::DiscoverCslPackages(plugin.generic_string(), "");
    Expect(FindName(packages, "FromExact") != nullptr, "exact csl folder is used");
    Expect(FindName(packages, "FromOther") == nullptr, "CSL is not used when csl exists");
    fs::remove_all(root);
}

void TestLoaderPath() {
    ExpectEq(ruatc::CslPathForLoader(""), "", "empty loader path");
    ExpectEq(ruatc::CslPathForLoader("C:/XP/csl/BB/"),
#if defined(_WIN32)
             "C:\\XP\\csl\\BB",
#else
             "C:/XP/csl/BB",
#endif
             "strip trailing slash");
    ExpectEq(ruatc::CslPathForLoader("C:\\XP\\csl\\BB\\"),
#if defined(_WIN32)
             "C:\\XP\\csl\\BB",
#else
             "C:\\XP\\csl\\BB",
#endif
             "already native");
#if defined(_WIN32)
    ExpectEq(ruatc::CslPathForLoader("C:/"), "C:\\", "drive root kept");
    ExpectEq(ruatc::CslPathForLoader("C:\\"), "C:\\", "drive root backslash kept");
    ExpectEq(ruatc::CslPathForLoader("\\\\server\\share\\csl\\"), "\\\\server\\share\\csl",
             "unc trailing slash");
#else
    ExpectEq(ruatc::CslPathForLoader("/opt/csl/BB/"), "/opt/csl/BB", "posix trailing slash");
    ExpectEq(ruatc::CslPathForLoader("/"), "/", "posix root kept");
#endif
}

void TestFallbackChoice() {
    ExpectEq(ruatc::FallbackLibraryObject("B738"), "lib/airport/aircraft/airliners/jet_c.obj", "B738");
    ExpectEq(ruatc::FallbackLibraryObject("b738"), "lib/airport/aircraft/airliners/jet_c.obj", "b738");
    ExpectEq(ruatc::FallbackLibraryObject("A320"), "lib/airport/aircraft/airliners/jet_c.obj", "A320");
    ExpectEq(ruatc::FallbackLibraryObject("B77W"), "lib/airport/aircraft/airliners/heavy_e.obj", "B77W");
    ExpectEq(ruatc::FallbackLibraryObject("A388"), "lib/airport/aircraft/airliners/heavy_e.obj", "A388");
    ExpectEq(ruatc::FallbackLibraryObject("C172"), "lib/airport/aircraft/general_aviation/prop_a.obj", "C172");
    ExpectEq(ruatc::FallbackLibraryObject("AT76"), "lib/airport/aircraft/general_aviation/prop_a.obj", "AT76");
    ExpectEq(ruatc::FallbackLibraryObject("ZZZZ"), "lib/airport/aircraft/airliners/jet_c.obj", "unknown");
    ExpectEq(ruatc::FallbackLibraryObject(""), "lib/airport/aircraft/airliners/jet_c.obj", "empty type");
    ExpectEq(ruatc::FallbackLibraryObject("  A321 "), "lib/airport/aircraft/airliners/jet_c.obj", "trimmed");

    ExpectEq(ruatc::FallbackObjectRelative("/xp/Resources/plugins/ru-atc-traffic"),
             "Resources/plugins/ru-atc-traffic/fallback/generic.obj", "relative obj");
    ExpectEq(ruatc::FallbackObjectRelative("/xp/resources/Plugins/RU"),
             "resources/Plugins/RU/fallback/generic.obj", "relative obj keeps case");
    Expect(ruatc::FallbackObjectRelative("/tmp/not-a-plugin").empty(), "obj outside plugins");
    Expect(ruatc::FallbackObjectRelative("").empty(), "empty root");
}

}  // namespace

int main() {
    try {
        TestDiscovery();
        TestExactFolderWins();
        TestLoaderPath();
        TestFallbackChoice();
    } catch (const std::exception& ex) {
        std::cerr << "FAIL exception " << ex.what() << "\n";
        return 1;
    }
    if (gFailed != 0) {
        std::cerr << gFailed << " failed\n";
        return 1;
    }
    std::cout << "ok\n";
    return 0;
}
