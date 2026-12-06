"""Куда установщик кладёт плагин и что деинсталлятор имеет право стереть."""
from pathlib import Path

from ru_atc import __version__
from installer.plugin_deploy import (
    COMPONENT_DESCRIPTION,
    INSTALL_PATH_FILE,
    PLUGIN_FOLDER,
    RESTORE_NAME,
    XPL_RELATIVE,
    apply_plugin_uninstall,
    is_our_plugin_dir,
    require_plugin_layout,
    restore_uninstall_warning,
    stage_plugin_package,
    xplane_plugin_dir,
)
from installer.stage_plugin import default_source

ROOT = Path(__file__).resolve().parents[1]


def test_plugin_dir_is_only_ours():
    steam = r"J:\SteamLibrary\steamapps\common\X-Plane 12"
    dest = xplane_plugin_dir(steam + "\\")
    assert dest is not None
    assert is_our_plugin_dir(dest)
    assert dest.name == PLUGIN_FOLDER
    assert dest.parent.name == "plugins"
    assert "X-Plane 12" in str(dest) and "Resources" in str(dest)
    assert xplane_plugin_dir("  ") is None
    assert xplane_plugin_dir("") is None
    plugins = Path(steam) / "Resources" / "plugins"
    assert not is_our_plugin_dir(plugins)
    assert not is_our_plugin_dir(plugins / "LiveTraffic")
    assert not is_our_plugin_dir(plugins / PLUGIN_FOLDER / "win_x64")
    assert not is_our_plugin_dir(Path(r"C:\plugins") / PLUGIN_FOLDER)
    assert is_our_plugin_dir(plugins / "RU-ATC-TRAFFIC")


def test_uninstall_keeps_restore_and_leaves_other_plugins(tmp_path):
    plugins = tmp_path / "X-Plane 12" / "Resources" / "plugins"
    ours = plugins / PLUGIN_FOLDER
    (ours / "win_x64").mkdir(parents=True)
    (ours / "win_x64" / "ru-atc-traffic.xpl").write_bytes(b"xpl")
    (ours / "csl" / "BB").mkdir(parents=True)
    (ours / "csl" / "BB" / "xsb_aircraft.txt").write_text("x", encoding="utf-8")
    (ours / RESTORE_NAME).write_text("radio 0.8\natis 1\nai 4\n", encoding="utf-8")
    other = plugins / "LiveTraffic" / "win_x64"
    other.mkdir(parents=True)
    (other / "LiveTraffic.xpl").write_bytes(b"lt")
    resources = plugins.parent
    (resources / "default data").mkdir()

    warning = apply_plugin_uninstall(ours)
    assert warning is not None
    assert "Файл не удаляется" in warning
    assert RESTORE_NAME in warning
    assert "Другие плагины не трогаются" in warning
    assert (ours / RESTORE_NAME).read_text(encoding="utf-8").startswith("radio")
    assert not (ours / "win_x64").exists()
    assert not (ours / "csl").exists()
    assert (other / "LiveTraffic.xpl").read_bytes() == b"lt"
    assert (resources / "default data").is_dir()

    assert apply_plugin_uninstall(plugins) is None
    assert apply_plugin_uninstall(plugins / "LiveTraffic") is None
    assert (other / "LiveTraffic.xpl").is_file()


def test_uninstall_removes_folder_when_restore_is_absent(tmp_path):
    ours = tmp_path / "X-Plane 12" / "Resources" / "plugins" / PLUGIN_FOLDER
    (ours / "win_x64").mkdir(parents=True)
    (ours / "win_x64" / "ru-atc-traffic.xpl").write_bytes(b"xpl")
    assert apply_plugin_uninstall(ours) is None
    assert not ours.exists()
    assert (tmp_path / "X-Plane 12" / "Resources" / "plugins").is_dir()


def test_stage_requires_win_x64_and_drops_restore(tmp_path):
    source = tmp_path / "package" / PLUGIN_FOLDER
    (source / "win_x64").mkdir(parents=True)
    try:
        require_plugin_layout(source)
    except SystemExit as exc:
        assert "win_x64/ru-atc-traffic.xpl" in str(exc)
    else:
        raise AssertionError("пустой пакет должен остановить сборку")
    xpl = source / XPL_RELATIVE
    xpl.write_bytes(b"MZ")
    (source / RESTORE_NAME).write_text("radio 1\n", encoding="utf-8")
    (source / "Resources").mkdir()
    (source / "Resources" / "Doc8643.txt").write_text("x", encoding="utf-8")
    staged = stage_plugin_package(source, tmp_path / "dist" / "plugin" / PLUGIN_FOLDER)
    assert (staged / XPL_RELATIVE).read_bytes() == b"MZ"
    assert (staged / "Resources" / "Doc8643.txt").is_file()
    assert not (staged / RESTORE_NAME).exists()
    assert (source / RESTORE_NAME).is_file()


def test_restore_warning_names_the_file():
    text = restore_uninstall_warning(r"D:\X-Plane 12\Resources\plugins\ru-atc-traffic")
    assert "stock_atc.restore" in text
    assert "Файл не удаляется" in text
    assert text.endswith("stock_atc.restore")


def test_installer_script_matches_deploy_rules():
    iss = (ROOT / "installer" / "ru-atc.iss").read_text(encoding="utf-8-sig")
    assert f'Description: "{COMPONENT_DESCRIPTION}"' in iss
    assert "Name: \"plugin\"" in iss
    assert 'Source: "..\\dist\\plugin\\ru-atc-traffic\\*"' in iss
    assert "Resources\\plugins\\ru-atc-traffic" in iss
    assert "ShouldCopyPlugin" in iss
    assert "IsOurPluginDir" in iss
    assert INSTALL_PATH_FILE in iss
    read_path = iss.split("function ReadPluginInstallPath", 1)[1].split("function ", 1)[0]
    assert "LoadStringsFromFile" in read_path
    assert "LoadStringFromFile" not in read_path
    remember = iss.split("procedure RememberPluginDir", 1)[1].split("procedure ", 1)[0]
    assert "SaveStringsToFile" in remember
    assert RESTORE_NAME in iss
    assert "Файл не удаляется" in iss
    assert "Другие плагины не трогаются" in iss
    uninstall = iss.split("procedure CurUninstallStepChanged", 1)[1]
    assert "RemoveOurPlugin(SavedPluginDir)" in uninstall
    assert "WarnIfRestore(SavedPluginDir)" in uninstall
    trees = [line for line in uninstall.splitlines() if "DelTree(" in line]
    assert len(trees) == 2
    assert all(("models" in line or "cache" in line) for line in trees)
    remove = iss.split("procedure RemoveOurPlugin", 1)[1].split("procedure ", 1)[0]
    assert "IsOurPluginDir" in remove
    assert "stock_atc.restore" in remove
    assert "DelTree(" in remove
    assert "Resources\\plugins\\*" not in iss
    ps1 = (ROOT / "installer" / "build.ps1").read_text(encoding="utf-8")
    assert "stage_plugin.py" in ps1
    assert "build\\pyinstaller" in ps1
    assert "win_x64\\ru-atc-traffic.xpl" in ps1
    workflow = (ROOT / ".github" / "workflows" / "installer.yml").read_text(encoding="utf-8")
    assert "submodules: recursive" in workflow
    assert "cmake -B build -S plugin -A x64" in workflow
    assert "installer\\build.ps1" in workflow
    header = (ROOT / "plugin" / "src" / "protocol_limits.h").read_text(encoding="utf-8")
    assert "kPluginVersion = RU_ATC_PLUGIN_VERSION" in header
    assert "0.4.0-beta" not in header
    assert __version__ not in header
    cmake = (ROOT / "plugin" / "CMakeLists.txt").read_text(encoding="utf-8")
    assert "ru_atc/__init__.py" in cmake
    assert "ru_atc_version.h.in" in cmake
    assert "@RU_ATC_VERSION@" in (
        ROOT / "plugin" / "src" / "ru_atc_version.h.in"
    ).read_text(encoding="utf-8")
    assert default_source(ROOT) == ROOT / "build" / "package" / PLUGIN_FOLDER
