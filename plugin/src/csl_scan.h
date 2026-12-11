// Поиск пакетов CSL и выбор статичной модели. Без X-Plane: это гоняет CTest.
// Функции только читают каталоги. Чужие пакеты LiveTraffic и xPilot не меняются.

#pragma once

#include <string>
#include <vector>

namespace ruatc {

struct CslPackage {
    // Имя папки пакета, как оно попадёт в status.csl_names. При повторе — с пометкой источника.
    std::string name;
    // Каталог, в котором лежит xsb_aircraft.txt. UTF-8, прямые слэши.
    std::string path;
    // plugin, resources, settings, livetraffic или xpilot.
    std::string origin;
};

// Корни, в таком порядке:
//   <plugin>/csl (имя папки без учёта регистра — основной каталог),
//   <plugin>/Resources/CSL,
//   settings_path, если он не пуст,
//   соседние LiveTraffic/Resources/CSL и ShippedCSL,
//   соседний xPilot/Resources/CSL.
// Пакет — каталог с xsb_aircraft.txt, не глубже пяти уровней. Папка fallback не пакет.
// settings_path уже абсолютный, если его так вернул разбор cfg.
std::vector<CslPackage> DiscoverCslPackages(const std::string& plugin_root,
                                            const std::string& settings_path);

// Путь для XPMPLoadCSLPackage и для каталога Resources у XPMPMultiplayerInit.
// В CslPackage::path слэши прямые: так путь удобно сравнивать и писать в лог.
// XPMP2 3.7.0 читает каталог пакета через XPLMGetDirectoryContents. На Windows
// этой функции нужны обратные слэши и путь без хвостового разделителя, иначе
// список файлов пуст и xsb_aircraft.txt «не находится».
std::string CslPathForLoader(const std::string& utf8_path);

// Виртуальный путь библиотеки X-Plane для статичного борта без анимации.
// Узкофюзеляжный, тяжёлый или лёгкий — по типу ICAO. Неизвестный тип — узкофюзеляжный.
const char* FallbackLibraryObject(const std::string& icao);

// Путь от корня X-Plane к fallback/generic.obj этого плагина.
// Пустая строка, если плагин лежит не в Resources/plugins/<имя>.
std::string FallbackObjectRelative(const std::string& plugin_root);

}  // namespace ruatc
