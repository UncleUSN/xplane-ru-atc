"""Положить собранный плагин в dist/plugin/ru-atc-traffic для Inno Setup.

Источник: переменная RU_ATC_PLUGIN_DIR или build/package/ru-atc-traffic.
Вызывается из installer/build.ps1 после сборки CMake. На Linux этот файл
только импортируют тесты: exe здесь не создаётся.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from installer.plugin_deploy import stage_plugin_package  # noqa: E402


def default_source(root: Path) -> Path:
    override = os.environ.get("RU_ATC_PLUGIN_DIR", "").strip()
    if override:
        return Path(override)
    return root / "build" / "package" / "ru-atc-traffic"


def main(argv: list[str] | None = None) -> None:
    del argv
    source = default_source(_ROOT)
    dest = _ROOT / "dist" / "plugin" / "ru-atc-traffic"
    staged = stage_plugin_package(source, dest)
    print(f"Плагин для установщика: {staged}")


if __name__ == "__main__":
    main()
