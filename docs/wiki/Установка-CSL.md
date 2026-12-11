# Установка CSL

Плагин `ru-atc-traffic` рисует чужие борта моделями CSL: Bluebell, X-CSL и другие пакеты с файлом `xsb_aircraft.txt`. Модель подбирает XPMP2 по типу ICAO и коду авиакомпании. Если точного типа нет, берётся похожий по файлам `related.txt` и `Doc8643.txt` в папке `Resources` плагина (их кладёт сборка, править не нужно).

Пакеты только читаются. Каталоги LiveTraffic и xPilot плагин не копирует и не изменяет.

Нет ни одного пакета — борт всё равно виден: статичный объект библиотеки X-Plane (`lib/airport/aircraft/...`), без анимации шасси и огней. В `status` поле `csl` равно `none`. Окно программы пишет предупреждение и даёт ссылку на эту страницу.

## Куда положить Bluebell

Папка плагина обычно называется `ru-atc-traffic`. Имя может быть другим: X-Plane грузит любой каталог в `Resources/plugins`, где есть `win_x64/<имя>.xpl`. Рядом с `win_x64` лежит `csl`.

```text
X-Plane 12/Resources/plugins/ru-atc-traffic/
  win_x64/ru-atc-traffic.xpl
  csl/
    BB_Boeing/xsb_aircraft.txt
    BB_Airbus/xsb_aircraft.txt
  Resources/          файлы XPMP2, в том числе related.txt и Doc8643.txt
  fallback/           серый бокс, если объект библиотеки X-Plane не открылся
  ru-atc-traffic.cfg
```

Каждая подпапка `csl`, в которой есть `xsb_aircraft.txt`, — отдельный пакет. Так устроены семьи Bluebell: `BB_Boeing`, `BB_Airbus` и остальные. Распакуйте архив так, чтобы файл индекса лежал прямо в папке семьи, без лишней обёртки вроде `csl/Bluebell/Bluebell/BB_Boeing`.

Регистр имени `csl` не важен: подойдут и `csl`, и `CSL`. Если на диске есть обе папки, берётся точное имя `csl`.

X-CSL ставится так же: своей подпапкой внутрь `csl`, рядом с Bluebell.

Старое место тоже читается: `Resources/CSL` внутри папки плагина. Новые пакеты кладите в `csl`.

CSL — это не самолёт, которым летаете вы. В папку `Aircraft` симулятора его класть не нужно.

С обоими пакетами Bluebell типы A320 и B738 совпадают точно: узкофюзеляжный Airbus и Boeing 737. Ливрея берётся по коду авиакомпании, если она есть в пакете; иначе — другая ливрея того же типа.

## Путь в настройках

В `ru-atc-traffic.cfg` рядом с плагином можно указать каталог явно. Пустое значение нормально: плагин сам смотрит `csl`, `Resources/CSL` и пакеты LiveTraffic/xPilot.

```text
csl_path=C:\X-Plane 12\Resources\plugins\ru-atc-traffic\csl
```

Путь может указывать и на одну папку пакета (`...\csl\BB_Boeing`), и на каталог, внутри которого лежат несколько пакетов. Относительный путь считается от папки плагина. Кавычки вокруг пути со пробелами снимаются.

## Уже стоит LiveTraffic или xPilot

Второй раз качать Bluebell не нужно. Плагин сам находит и только читает:

* `Resources/plugins/LiveTraffic/Resources/CSL`
* `Resources/plugins/LiveTraffic/Resources/ShippedCSL`
* `Resources/plugins/xPilot/Resources/CSL`

Имена папок `LiveTraffic` и `xPilot` ищутся без учёта регистра. Свои файлы этих плагинов не переписываются. Свой путь, который LiveTraffic хранит вне этих каталогов, сюда не входит: его можно записать в `csl_path`.

## Если пакетов нет

В журнале сима (`Log.txt`) строка `RU ATC Traffic:` скажет, что пакеты не найдены. Борт рисуется статичным объектом:

* узкофюзеляжный (A320, B738 и близкие) — `lib/airport/aircraft/airliners/jet_c.obj`;
* тяжёлый (B77W, A388 и близкие) — `lib/airport/aircraft/airliners/heavy_e.obj`;
* лёгкий и турбовинтовой — `lib/airport/aircraft/general_aviation/prop_a.obj`.

Анимации нет. Если объект библиотеки не открылся, берётся `fallback/generic.obj` из папки плагина. На TCAS такой борт может не попасть: слот XPMP2 без модели CSL не создаётся. С установленным Bluebell борт и рисуется моделью, и идёт на TCAS.

Путь с кириллицей XPMP2 3.7.0 не открывает. Каталог X-Plane и `csl_path` держите латиницей, например `J:\SteamLibrary\steamapps\common\X-Plane 12\...`.

Дальше: [[Протокол плагина|что плагин сообщает в status]].
