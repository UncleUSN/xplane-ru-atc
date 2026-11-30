#include "csl_scan.h"

#include <algorithm>
#include <cctype>
#include <filesystem>
#include <optional>
#include <set>
#include <system_error>
#include <vector>

#if defined(_WIN32)
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#endif

namespace ruatc {
namespace {

namespace fs = std::filesystem;

constexpr int kWalkDepth = 5;

const char* kJet = "lib/airport/aircraft/airliners/jet_c.obj";
const char* kHeavy = "lib/airport/aircraft/airliners/heavy_e.obj";
const char* kProp = "lib/airport/aircraft/general_aviation/prop_a.obj";

struct Rule {
    const char* prefix;
    const char* object;
};

// Более длинный префикс побеждает. C172 не должен попасть в C17.
const Rule kRules[] = {
    {"A388", kHeavy}, {"A380", kHeavy}, {"A359", kHeavy}, {"A35K", kHeavy},
    {"A332", kHeavy}, {"A333", kHeavy}, {"A338", kHeavy}, {"A339", kHeavy},
    {"A342", kHeavy}, {"A343", kHeavy}, {"A345", kHeavy}, {"A346", kHeavy},
    {"A306", kHeavy}, {"A30B", kHeavy}, {"A310", kHeavy},
    {"A318", kJet},   {"A319", kJet},   {"A320", kJet},   {"A321", kJet},
    {"A20N", kJet},   {"A21N", kJet},   {"A124", kHeavy}, {"A225", kHeavy},
    {"B741", kHeavy}, {"B742", kHeavy}, {"B743", kHeavy}, {"B744", kHeavy}, {"B748", kHeavy},
    {"B762", kHeavy}, {"B763", kHeavy}, {"B764", kHeavy},
    {"B772", kHeavy}, {"B773", kHeavy}, {"B77L", kHeavy}, {"B77W", kHeavy},
    {"B788", kHeavy}, {"B789", kHeavy}, {"B78X", kHeavy},
    {"B731", kJet},   {"B732", kJet},   {"B733", kJet},   {"B734", kJet},
    {"B735", kJet},   {"B736", kJet},   {"B737", kJet},   {"B738", kJet}, {"B739", kJet},
    {"B37M", kJet},   {"B38M", kJet},   {"B39M", kJet},
    {"B752", kJet},   {"B753", kJet},   {"B350", kProp},
    {"C172", kProp},  {"C152", kProp},  {"C150", kProp},  {"C182", kProp},
    {"C206", kProp},  {"C208", kProp},  {"C130", kHeavy}, {"C17", kHeavy},
    {"AT42", kProp},  {"AT43", kProp},  {"AT45", kProp},  {"AT46", kProp},
    {"AT72", kProp},  {"AT73", kProp},  {"AT75", kProp},  {"AT76", kProp},
    {"DH8A", kProp},  {"DH8B", kProp},  {"DH8C", kProp},  {"DH8D", kProp},
    {"SF34", kProp},
    {"E170", kJet},   {"E75L", kJet},   {"E75S", kJet},   {"E190", kJet}, {"E195", kJet},
    {"E290", kJet},   {"E295", kJet},
    {"CRJ1", kJet},   {"CRJ2", kJet},   {"CRJ7", kJet},   {"CRJ9", kJet}, {"CRJX", kJet},
    {"MD11", kHeavy}, {"MD81", kJet},   {"MD82", kJet},   {"MD83", kJet},
    {"MD87", kJet},   {"MD88", kJet},   {"MD90", kJet},
    {"SU95", kJet},   {"BCS1", kJet},   {"BCS3", kJet},
    {"B73", kJet},    {"B74", kHeavy},  {"B76", kHeavy},  {"B77", kHeavy}, {"B78", kHeavy},
    {"A33", kHeavy},  {"A34", kHeavy},  {"A35", kHeavy},  {"A38", kHeavy},
    {"AT7", kProp},   {"AT4", kProp},   {"DH8", kProp},
};

std::string LowerAscii(std::string text) {
    for (char& ch : text) {
        const auto c = static_cast<unsigned char>(ch);
        if (c >= 'A' && c <= 'Z') {
            ch = static_cast<char>(c - 'A' + 'a');
        }
    }
    return text;
}

bool EqualsAscii(const std::string& left, const std::string& right) {
    return LowerAscii(left) == LowerAscii(right);
}

std::string TrimAscii(const std::string& text) {
    std::size_t begin = 0;
    while (begin < text.size() &&
           std::isspace(static_cast<unsigned char>(text[begin]))) {
        ++begin;
    }
    std::size_t end = text.size();
    while (end > begin && std::isspace(static_cast<unsigned char>(text[end - 1]))) {
        --end;
    }
    return text.substr(begin, end - begin);
}

fs::path PathFromUtf8(const std::string& text) {
    if (text.empty()) {
        return {};
    }
#if defined(_WIN32)
    const int size = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, text.data(),
                                         static_cast<int>(text.size()), nullptr, 0);
    if (size <= 0) {
        return fs::path(text);
    }
    std::wstring wide(static_cast<std::size_t>(size), L'\0');
    MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, text.data(), static_cast<int>(text.size()),
                        wide.data(), size);
    return fs::path(wide);
#else
    return fs::path(text);
#endif
}

std::string PathToUtf8(const fs::path& path) {
#if defined(_WIN32)
    const std::wstring wide = path.generic_wstring();
    if (wide.empty()) {
        return {};
    }
    const int size = WideCharToMultiByte(CP_UTF8, 0, wide.data(), static_cast<int>(wide.size()),
                                         nullptr, 0, nullptr, nullptr);
    if (size <= 0) {
        return {};
    }
    std::string utf8(static_cast<std::size_t>(size), '\0');
    WideCharToMultiByte(CP_UTF8, 0, wide.data(), static_cast<int>(wide.size()), utf8.data(), size,
                        nullptr, nullptr);
    return utf8;
#else
    return path.generic_string();
#endif
}

fs::path Canonical(const fs::path& path) {
    std::error_code error;
    fs::path canon = fs::weakly_canonical(path, error);
    if (error || canon.empty()) {
        canon = fs::absolute(path, error);
    }
    if (canon.empty()) {
        return path.lexically_normal();
    }
    return canon.lexically_normal();
}

std::string CanonKey(const fs::path& path) {
    std::string key = PathToUtf8(Canonical(path));
#if defined(_WIN32)
    key = LowerAscii(key);
#endif
    return key;
}

std::optional<fs::path> FindChild(const fs::path& dir, const std::string& name) {
    std::error_code error;
    if (dir.empty() || !fs::is_directory(dir, error)) {
        return std::nullopt;
    }
    std::vector<fs::path> matches;
    fs::directory_iterator it(dir, fs::directory_options::skip_permission_denied, error);
    const fs::directory_iterator end;
    for (; !error && it != end; it.increment(error)) {
        std::error_code status;
        if (!it->is_directory(status)) {
            continue;
        }
        if (EqualsAscii(PathToUtf8(it->path().filename()), name)) {
            matches.push_back(it->path());
        }
    }
    if (matches.empty()) {
        return std::nullopt;
    }
    // На Linux csl и CSL — разные каталоги. Порядок directory_iterator не задан,
    // поэтому сначала точное написание (его и просит вызов), иначе стабильное имя.
    std::sort(matches.begin(), matches.end(), [](const fs::path& left, const fs::path& right) {
        const std::string a = PathToUtf8(left.filename());
        const std::string b = PathToUtf8(right.filename());
        const std::string folded_a = LowerAscii(a);
        const std::string folded_b = LowerAscii(b);
        if (folded_a != folded_b) {
            return folded_a < folded_b;
        }
        return a < b;
    });
    for (const fs::path& match : matches) {
        if (PathToUtf8(match.filename()) == name) {
            return match;
        }
    }
    return matches.front();
}

bool HasAircraftIndex(const fs::path& dir) {
    std::error_code error;
    fs::directory_iterator it(dir, fs::directory_options::skip_permission_denied, error);
    const fs::directory_iterator end;
    for (; !error && it != end; it.increment(error)) {
        std::error_code status;
        if (!it->is_regular_file(status)) {
            continue;
        }
        if (EqualsAscii(PathToUtf8(it->path().filename()), "xsb_aircraft.txt")) {
            return true;
        }
    }
    return false;
}

struct Found {
    fs::path path;
    std::string origin;
};

void Walk(const fs::path& dir, const std::string& origin, int depth, std::vector<Found>& out,
          std::set<std::string>& seen) {
    if (depth > kWalkDepth || dir.empty()) {
        return;
    }
    std::error_code error;
    if (!fs::is_directory(dir, error)) {
        return;
    }
    if (EqualsAscii(PathToUtf8(dir.filename()), "fallback")) {
        return;
    }
    const std::string key = CanonKey(dir);
    if (!seen.insert(key).second) {
        return;
    }
    if (HasAircraftIndex(dir)) {
        out.push_back(Found{dir, origin});
        return;
    }
    if (depth == kWalkDepth) {
        return;
    }
    std::vector<fs::path> children;
    fs::directory_iterator it(dir, fs::directory_options::skip_permission_denied, error);
    const fs::directory_iterator end;
    for (; !error && it != end; it.increment(error)) {
        std::error_code status;
        if (it->is_directory(status)) {
            children.push_back(it->path());
        }
    }
    std::sort(children.begin(), children.end(), [](const fs::path& left, const fs::path& right) {
        const std::string a = PathToUtf8(left.filename());
        const std::string b = PathToUtf8(right.filename());
        const std::string folded_a = LowerAscii(a);
        const std::string folded_b = LowerAscii(b);
        if (folded_a != folded_b) {
            return folded_a < folded_b;
        }
        return a < b;
    });
    for (const fs::path& child : children) {
        Walk(child, origin, depth + 1, out, seen);
    }
}

void AddRoot(std::vector<std::pair<fs::path, std::string>>& roots, const std::optional<fs::path>& path,
             const std::string& origin) {
    if (!path || path->empty()) {
        return;
    }
    std::error_code error;
    if (!fs::is_directory(*path, error)) {
        return;
    }
    roots.emplace_back(*path, origin);
}

std::string UniqueName(const std::string& base, const std::string& origin, std::set<std::string>& used) {
    if (used.insert(base).second) {
        return base;
    }
    const std::string marked = base + " (" + origin + ")";
    if (used.insert(marked).second) {
        return marked;
    }
    for (int index = 2; index < 1000; ++index) {
        const std::string numbered = marked + " " + std::to_string(index);
        if (used.insert(numbered).second) {
            return numbered;
        }
    }
    return marked;
}

}  // namespace

std::string CslPathForLoader(const std::string& utf8_path) {
    std::string path = utf8_path;
#if defined(_WIN32)
    for (char& ch : path) {
        if (ch == '/') {
            ch = '\\';
        }
    }
#endif
    while (path.size() > 1 && (path.back() == '/' || path.back() == '\\')) {
        // «C:\» без хвостового слэша превращается в «C:» — это текущий каталог диска, не корень.
        if (path.size() == 3 && path[1] == ':') {
            break;
        }
        path.pop_back();
    }
    return path;
}

std::vector<CslPackage> DiscoverCslPackages(const std::string& plugin_root,
                                            const std::string& settings_path) {
    const fs::path plugin = PathFromUtf8(plugin_root);
    std::vector<std::pair<fs::path, std::string>> roots;
    if (!plugin.empty()) {
        AddRoot(roots, FindChild(plugin, "csl"), "plugin");
        if (const auto resources = FindChild(plugin, "Resources")) {
            AddRoot(roots, FindChild(*resources, "CSL"), "resources");
        }
    }
    if (!settings_path.empty()) {
        AddRoot(roots, PathFromUtf8(settings_path), "settings");
    }
    if (!plugin.empty()) {
        const fs::path plugins = plugin.parent_path();
        if (const auto live = FindChild(plugins, "LiveTraffic")) {
            if (const auto resources = FindChild(*live, "Resources")) {
                AddRoot(roots, FindChild(*resources, "CSL"), "livetraffic");
                AddRoot(roots, FindChild(*resources, "ShippedCSL"), "livetraffic");
            }
        }
        if (const auto xpilot = FindChild(plugins, "xPilot")) {
            if (const auto resources = FindChild(*xpilot, "Resources")) {
                AddRoot(roots, FindChild(*resources, "CSL"), "xpilot");
            }
        }
    }

    std::vector<Found> found;
    std::set<std::string> seen;
    for (const auto& root : roots) {
        Walk(root.first, root.second, 0, found, seen);
    }

    std::vector<CslPackage> packages;
    std::set<std::string> names;
    packages.reserve(found.size());
    for (const Found& item : found) {
        CslPackage package;
        package.name = UniqueName(PathToUtf8(item.path.filename()), item.origin, names);
        package.path = PathToUtf8(Canonical(item.path));
        package.origin = item.origin;
        packages.push_back(std::move(package));
    }
    return packages;
}

const char* FallbackLibraryObject(const std::string& icao_raw) {
    const std::string icao = LowerAscii(TrimAscii(icao_raw));
    // LowerAscii already folded case. Compare prefixes in lower case.
    const char* best_object = kJet;
    std::size_t best_len = 0;
    if (icao.empty()) {
        return best_object;
    }
    for (const Rule& rule : kRules) {
        const std::string prefix = LowerAscii(rule.prefix);
        if (prefix.size() <= best_len || icao.size() < prefix.size()) {
            continue;
        }
        if (icao.compare(0, prefix.size(), prefix) == 0) {
            best_object = rule.object;
            best_len = prefix.size();
        }
    }
    return best_object;
}

std::string FallbackObjectRelative(const std::string& plugin_root) {
    const fs::path plugin = PathFromUtf8(plugin_root);
    if (plugin.empty()) {
        return {};
    }
    const fs::path plugins = plugin.parent_path();
    const fs::path resources = plugins.parent_path();
    if (!EqualsAscii(PathToUtf8(plugins.filename()), "plugins")) {
        return {};
    }
    if (!EqualsAscii(PathToUtf8(resources.filename()), "Resources")) {
        return {};
    }
    const std::string folder = PathToUtf8(plugin.filename());
    if (folder.empty() || folder == "." || folder == "..") {
        return {};
    }
    return PathToUtf8(resources.filename()) + "/" + PathToUtf8(plugins.filename()) + "/" + folder +
           "/fallback/generic.obj";
}

}  // namespace ruatc
