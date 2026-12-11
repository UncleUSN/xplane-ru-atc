"""Куда установщик кладёт плагин и что деинсталлятор имеет право стереть.

Правила те же, что в installer/ru-atc.iss (Pascal их повторяет: Inno Setup
Python не вызывает). Тесты гоняют эту копию, а скрипт мастера проверяют по тексту.

Папка только ``<X-Plane>/Resources/plugins/ru-atc-traffic``. Соседние плагины
не трогаем. ``stock_atc.restore`` в этой папке — исходные громкость радио,
ATIS и число AI, которые плагин ещё не вернул. Файл не удаляем: повторная
установка и запуск X-Plane прочитают его сами.
"""
from __future__ import annotations

import shutil
from pathlib import Path

PLUGIN_FOLDER = "ru-atc-traffic"
RESTORE_NAME = "stock_atc.restore"
XPL_RELATIVE = Path("win_x64") / "ru-atc-traffic.xpl"
COMPONENT_DESCRIPTION = "Плагин трафика"
INSTALL_PATH_FILE = "plugin-install.txt"


def _parts(path: Path | str) -> list[str]:
    text = str(path).strip().strip('"').strip("'").replace("/", "\\").rstrip("\\")
    return [part for part in text.split("\\") if part]


def is_our_plugin_dir(path: Path | str) -> bool:
    """True только для ``.../Resources/plugins/ru-atc-traffic``."""
    parts = _parts(path)
    if len(parts) < 4:
        return False
    return (
        parts[-1].casefold() == PLUGIN_FOLDER.casefold()
        and parts[-2].casefold() == "plugins"
        and parts[-3].casefold() == "resources"
    )


def xplane_plugin_dir(xplane_root: str) -> Path | None:
    """Папка плагина внутри установки X-Plane. Пустой корень — ничего не ставим."""
    root = xplane_root.strip().strip('"').strip("'").replace("/", "\\").rstrip("\\")
    if not root:
        return None
    dest = Path(root) / "Resources" / "plugins" / PLUGIN_FOLDER
    if not is_our_plugin_dir(dest):
        return None
    return dest


def restore_uninstall_warning(plugin_dir: Path | str) -> str:
    """Текст мастера, если ``stock_atc.restore`` ещё лежит в папке плагина."""
    path = str(plugin_dir).replace("/", "\\").rstrip("\\")
    return (
        "В папке плагина остался файл stock_atc.restore: "
        "громкость радио, ATIS и число AI X-Plane ещё не возвращены. "
        "Файл не удаляется. Поставьте компонент «Плагин трафика» снова и запустите X-Plane — "
        "значения вернутся сами. Остальное в Resources\\plugins\\ru-atc-traffic будет убрано. "
        "Другие плагины не трогаются. "
        + path + "\\stock_atc.restore"
    )


def apply_plugin_uninstall(plugin_dir: Path) -> str | None:
    """Удалить нашу папку плагина.

    Возвращает предупреждение, если ``stock_atc.restore`` оставлен на месте.
    Чужой путь (не ``Resources/plugins/ru-atc-traffic``) не меняет диск и возвращает None.
    """
    if not is_our_plugin_dir(plugin_dir) or not plugin_dir.is_dir():
        return None
    restore = plugin_dir / RESTORE_NAME
    warning = restore_uninstall_warning(plugin_dir) if restore.is_file() else None
    for child in list(plugin_dir.iterdir()):
        if warning is not None and child.name.casefold() == RESTORE_NAME.casefold():
            continue
        if child.is_symlink():
            child.unlink()
        elif child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()
    if warning is None:
        plugin_dir.rmdir()
    return warning


def require_plugin_layout(package: Path) -> Path:
    """Windows-раскладка, которую ждёт X-Plane: ``win_x64/ru-atc-traffic.xpl``."""
    xpl = package / XPL_RELATIVE
    if not xpl.is_file() or xpl.stat().st_size <= 0:
        raise SystemExit(
            f"В {package} нет непустого {XPL_RELATIVE.as_posix()}. "
            "Сначала соберите плагин: cmake -B build -S plugin -A x64 && "
            "cmake --build build --config Release"
        )
    return xpl


def stage_plugin_package(source: Path, dest: Path) -> Path:
    """Скопировать собранную папку плагина в каталог, который читает Inno Setup.

    ``stock_atc.restore`` в пакет не входит: это файл симулятора, не сборки.
    """
    require_plugin_layout(source)
    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)

    def _skip(directory: str, names: list[str]) -> set[str]:
        del directory
        return {name for name in names if name.casefold() == RESTORE_NAME.casefold()}

    shutil.copytree(source, dest, ignore=_skip)
    leftover = dest / RESTORE_NAME
    if leftover.exists():
        leftover.unlink()
    require_plugin_layout(dest)
    return dest
