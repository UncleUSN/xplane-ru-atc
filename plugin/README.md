# Плагин ru-atc-traffic

Каркас плагина X-Plane 12 для своего AI-трафика. Он загружается, пишет в `Log.txt` строки с префиксом `RU ATC Traffic`, инициализирует XPMP2 и при выгрузке его останавливает. Путь к CSL читается из `ru-atc-traffic.ini`. Бортов нет, TCAS не захватывается, UDP-протокола нет: его задаёт отдельная задача.

Программа на Python этой сборкой не меняется.

## Зависимости

Обе подключены git-сабмодулями и зафиксированы тегом:

| Путь | Откуда | Тег |
| --- | --- | --- |
| `plugin/lib/XPMP2` | [TwinFan/XPMP2](https://github.com/TwinFan/XPMP2), MIT | `v3.7.0` |
| `plugin/lib/SDK` | официальный [X-Plane/xpsdk](https://github.com/X-Plane/xpsdk) | `xpsdk_4.4.0-r2` |

Сабмодуль, а не FetchContent: XPMP2 по задаче лежит в `plugin/lib/XPMP2`, SDK — в `plugin/lib/SDK`. Коммит сабмодуля и есть версия, CMake ничего не скачивает. Внутри XPMP2 есть ещё одна копия SDK 4.3.0 (`lib/XPMP2/lib/SDK`); сборка её не использует.

Заголовки SDK 4.4. Макросы API те же, что у XPMP2: `XPLM200` … `XPLM400`. Точки входа SDK 4.4 плагин не вызывает, поэтому бинарник рассчитан на X-Plane 12, включая 12.4. FMOD выключен.

Клонирование:

```bash
git submodule update --init --recursive
```

## Сборка

Нужны CMake 3.20+ и компилятор C++17. Основная цель — Windows, MSVC, x64, конфигурация Release:

```bat
cmake -B build -S plugin -A x64
cmake --build build --config Release
```

На Visual Studio без `-A` платформа по умолчанию — Win32, её X-Plane 12 не загрузит. `CMakeLists.txt` в этом случае сам просит x64; если генератор уже был сконфигурирован как Win32, конфигурация остановится и попросит команду выше.

Проверка разбора ini, без симулятора:

```bash
ctest --test-dir build --output-on-failure -C Release
```

GitHub Actions собирает этот же проект на push и pull request, если изменились `plugin/`, `.gitmodules` или сам workflow, и гоняет этот тест. Артефакт — папка `ru-atc-traffic` с `.xpl`, `Resources`, ini и текстами лицензий. Рядом собирается Linux (`lin_x64`), macOS в CI нет.

Результат:

* `build/win_x64/ru-atc-traffic.xpl` — сам бинарник;
* `build/package/ru-atc-traffic/` — папка, которую можно положить в симулятор.

На Linux и macOS тот же `CMakeLists.txt` кладёт бинарник в `lin_x64` или `mac_x64`. Отдельной цели «только Windows» нет. На Linux символы XPLM не линкуются: их закрывает уже запущенный X-Plane.

## Установка в X-Plane 12

Скопировать `build/package/ru-atc-traffic` в `Resources/plugins/`:

```text
X-Plane 12/Resources/plugins/ru-atc-traffic/
  win_x64/ru-atc-traffic.xpl
  Resources/          Doc8643.txt, MapIcons.png, related.txt и остальные файлы XPMP2
  ru-atc-traffic.ini
  licenses/           XPMP2-MIT.txt и X-Plane-SDK-license.txt
```

Имя `win_x64/ru-atc-traffic.xpl` — раскладка, которую X-Plane 12 грузит у плагинов на XPMP2. В Plugin Admin плагин называется `RU ATC Traffic`, подпись `ru.atc.traffic`. В `Log.txt` при успехе есть строки `RU ATC Traffic:`.

Без папки `Resources` XPMP2 не инициализируется, и плагин останется выключенным.

## CSL

В `ru-atc-traffic.ini` один ключ, `csl_path`. Пустое значение — нормально для каркаса: в лог пишется, что путь не задан. Если ключ записан несколько раз, берётся последняя строка. Файл — UTF-8; метка BOM в начале, как у Блокнота, не мешает. Пробелы в пути допустимы, кавычки вокруг значения снимаются. Если путь указан, плагин передаёт его в `XPMPLoadCSLPackage`. Ошибку чтения CSL плагин пишет в лог и всё равно остаётся включённым. Поиск уже установленных пакетов сюда не входит.

Путь с не-ASCII (кириллица в каталоге X-Plane или в `csl_path`) на Windows упирается в XPMP2 3.7.0: библиотека проверяет файлы через `stat` и `ifstream` от узкой строки, а X-Plane отдаёт UTF-8. Каталог из одних латинских букв и пробелов, например `C:\X-Plane 12\...`, этому не мешает.
