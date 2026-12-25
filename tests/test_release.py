"""Версия 0.4.3-beta, каталог моделей и страницы мастера установщика."""
import io
import re
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from ru_atc import __version__, window_title
from ru_atc.config import app_root
from ru_atc.setup_config import apply_xplane_path, render_installed_config
from ru_atc.voice.catalog import (
    SILERO_MODEL_ID,
    SILERO_VOICES,
    VOSK_MODELS,
    default_speaker,
    default_vosk_id,
)
from ru_atc.voice.download import ModelDownloadError, ensure_vosk_model, safe_extract
from ru_atc.voice.voices import voice_gender

ROOT = Path(__file__).resolve().parents[1]


def test_version_is_single_source():
    assert __version__ == "0.4.3-beta"
    assert "0.4.3-beta" in window_title()
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "version =" not in text
    script = ROOT / "installer" / "print_version.py"
    assert "__init__.py" in script.read_text(encoding="utf-8")
    printed = subprocess.check_output([sys.executable, str(script)], text=True).strip()
    quad = subprocess.check_output([sys.executable, str(script), "--quad"], text=True).strip()
    assert printed == "0.4.3-beta"
    assert quad == "0.4.3.0"


_BETA_VERSION = re.compile(r"\d+\.\d+\.\d+-beta")
_VERSION_QUAD = re.compile(r"\d+\.\d+\.\d+\.\d+")
_SETUP_EXE = re.compile(r"RU-ATC-\d+\.\d+\.\d+(?:-beta)?-setup\.exe")
# Старые выпуски и чужой номер в тесте предупреждения. Текущий номер сюда не входит:
# его единственный источник — ru_atc.__version__.
_HISTORICAL_BETA = frozenset({
    "0.3.0-beta",
    "0.3.1-beta",
    "0.3.2-beta",
    "0.3.3-beta",
    "0.4.0-beta",
    "0.4.1-beta",
    "0.4.2-beta",
    "9.9.9-beta",
})
_NO_EMBEDDED_VERSION = (
    "plugin/src/",
    "plugin/tests/",
    "plugin/CMakeLists.txt",
)


def _version_parts(version: str) -> tuple[int, int, int]:
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(-beta)?", version)
    assert match, version
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _version_quad(version: str) -> str:
    nums = re.findall(r"\d+", version)[:4]
    while len(nums) < 4:
        nums.append("0")
    return ".".join(nums)


def _version_text_files():
    skip = {".git", "lib", "__pycache__", "build", "dist", ".venv", "venv"}
    roots = [
        ROOT / "tests",
        ROOT / "ru_atc",
        ROOT / "installer",
        ROOT / "docs",
        ROOT / "data",
        ROOT / "tools",
        ROOT / "plugin" / "protocol",
        ROOT / "plugin" / "src",
        ROOT / "plugin" / "tests",
        ROOT / ".github",
    ]
    named = [
        ROOT / "README.md",
        ROOT / "CONTRIBUTING.md",
        ROOT / "CHANGELOG.md",
        ROOT / "plugin" / "README.md",
        ROOT / "plugin" / "CMakeLists.txt",
        ROOT / "pyproject.toml",
    ]
    seen = set()
    for path in named:
        if path.is_file():
            seen.add(path)
            yield path
    for folder in roots:
        for path in folder.rglob("*"):
            if not path.is_file() or path.suffix.lower() not in {
                ".py", ".md", ".iss", ".h", ".cpp", ".json", ".yml", ".yaml",
                ".txt", ".cmake", ".ps1", ".in",
            }:
                continue
            if skip.intersection(path.parts):
                continue
            if path not in seen:
                seen.add(path)
                yield path


def test_version_files_agree_and_prerelease_is_beta():
    """Номер < 1.0.0 кончается на -beta, и файлы не держат другую текущую строку."""
    major, minor, patch = _version_parts(__version__)
    if (major, minor, patch) < (1, 0, 0):
        assert __version__.endswith("-beta")
    quad = _version_quad(__version__)
    printed = subprocess.check_output(
        [sys.executable, str(ROOT / "installer" / "print_version.py")], text=True,
    ).strip()
    printed_quad = subprocess.check_output(
        [sys.executable, str(ROOT / "installer" / "print_version.py"), "--quad"],
        text=True,
    ).strip()
    assert printed == __version__
    assert printed_quad == quad

    iss = (ROOT / "installer" / "ru-atc.iss").read_text(encoding="utf-8-sig")
    assert f'#define MyVersionInfo "{quad}"' in iss
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert readme.startswith(f"# RU ATC {__version__}\n")
    assert f"Сейчас это `{__version__}`" in (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert f"Сейчас это `{__version__}`" in changelog
    assert f"## [{__version__}]" in changelog
    wiki = ROOT / "docs" / "wiki"
    for name in ("Home.md", "_Footer.md", "_Sidebar.md"):
        assert __version__ in (wiki / name).read_text(encoding="utf-8")
    setup_name = f"RU-ATC-{__version__}-setup.exe"
    for name in ("Установка.md", "Сборка-установщика.md"):
        page = (wiki / name).read_text(encoding="utf-8")
        assert setup_name in page
    for path in [ROOT / "README.md", *wiki.glob("*.md")]:
        for found in _SETUP_EXE.findall(path.read_text(encoding="utf-8")):
            assert found == setup_name, f"{path.relative_to(ROOT)}: {found}"
    generated = list((ROOT / "installer" / "generated").glob("config-*.yaml"))
    assert generated
    for path in generated:
        first = path.read_text(encoding="utf-8-sig").splitlines()[0]
        assert first == f"# Файл создан установщиком RU ATC {__version__}."
    for rel in (
        "CHANGELOG.md",
        "docs/wiki/Сборка-установщика.md",
        "installer/print_version.py",
        "installer/ru-atc.iss",
    ):
        text = (ROOT / rel).read_text(encoding="utf-8-sig")
        quads = [
            item for item in _VERSION_QUAD.findall(text)
            if not item.startswith(("127.", "10.", "192.", "0.0."))
        ]
        assert quads, rel
        assert set(quads) == {quad}, (rel, quads)

    cmake = (ROOT / "plugin" / "CMakeLists.txt").read_text(encoding="utf-8")
    assert "../ru_atc/__init__.py" in cmake
    assert 'file(READ "${CMAKE_CURRENT_SOURCE_DIR}/../ru_atc/__init__.py"' in cmake
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "version =" not in pyproject

    for path in _version_text_files():
        rel = path.relative_to(ROOT).as_posix()
        tokens = _BETA_VERSION.findall(path.read_text(encoding="utf-8-sig"))
        if rel.startswith(_NO_EMBEDDED_VERSION) or rel in _NO_EMBEDDED_VERSION:
            assert tokens == [], f"{rel} хранит номер {tokens}, его подставляет CMake"
            continue
        unexpected = [
            token for token in tokens
            if token != __version__ and token not in _HISTORICAL_BETA
        ]
        assert unexpected == [], f"{rel}: {unexpected}"


def test_app_root_is_repo_when_not_frozen():
    assert app_root() == ROOT


def test_installer_paths_resolve_to_repo_root():
    """SPECPATH — каталог installer\\, не файл. Лишний .parent искал скрипт выше репозитория."""
    from installer.layout import repo_root_from_spec

    assert repo_root_from_spec(ROOT / "installer") == ROOT
    assert repo_root_from_spec(ROOT / "installer" / "ru_atc.spec") == ROOT
    with pytest.raises(SystemExit):
        repo_root_from_spec(ROOT)

    spec = (ROOT / "installer" / "ru_atc.spec").read_text(encoding="utf-8")
    assert "repo_root_from_spec" in spec
    assert ".parent.parent" not in spec
    assert "entrypoint.py" in spec
    assert "_sounddevice_data" in spec
    assert "torch.utils.tensorboard" in spec
    assert 'collect_all("sounddevice")' not in spec
    assert "plugin/protocol/v1" in spec
    assert "constants.json" in spec
    assert "envelope.schema.json" in spec
    assert (ROOT / "installer" / "entrypoint.py").is_file()
    entry = (ROOT / "installer" / "entrypoint.py").read_text(encoding="utf-8")
    assert "freeze_support" in entry
    assert "from ru_atc.app import main" in entry

    ps1 = (ROOT / "installer" / "build.ps1").read_text(encoding="utf-8")
    assert "Split-Path -Parent $PSScriptRoot" in ps1
    assert "MyInvocation.MyCommand.Path" not in ps1
    assert "PYTHONUTF8" in ps1
    assert "--smoke" in ps1
    assert "libportaudio64bit.dll" in ps1
    assert "models\\torch" in ps1

    iss = (ROOT / "installer" / "ru-atc.iss").read_text(encoding="utf-8-sig")
    assert "OutputDir=..\\dist\\installer" in iss
    assert 'Source: "..\\dist\\RU-ATC\\*"' in iss
    assert "..\\..\\" not in iss


def test_apply_xplane_path_rewrites_both_keys_and_appends_when_missing():
    text = "flight_plan_import:\n  xplane_path: \"\"\nnavdata:\n  xplane_path: \"\"\n# xplane_path: не трогать\n"
    got = apply_xplane_path(text, r"D:\X-Plane 12\\")
    assert got.count('xplane_path: "D:/X-Plane 12"') == 2
    assert "# xplane_path: не трогать" in got
    assert apply_xplane_path(text, "  ") == text
    bare = "callsign:\n  spoken: Тест\n"
    added = apply_xplane_path(bare, "E:/X-Plane 12")
    assert 'xplane_path: "E:/X-Plane 12"' in added
    assert "spoken: Тест" in added


def test_catalog_matches_code():
    assert [m["id"] for m in VOSK_MODELS] == [
        "vosk-model-small-ru-0.22",
        "vosk-model-ru-0.42",
    ]
    assert [v["id"] for v in SILERO_VOICES] == ["aidar", "baya", "kseniya", "xenia", "eugene"]
    assert sum(1 for m in VOSK_MODELS if m["default"]) == 1
    assert sum(1 for v in SILERO_VOICES if v["default"]) == 1
    assert default_vosk_id() == "vosk-model-small-ru-0.22"
    assert default_speaker() == "aidar"
    assert SILERO_MODEL_ID == "v4_ru"
    for voice in SILERO_VOICES:
        expected = "female" if voice["gender_ru"] == "женский" else "male"
        assert voice_gender(voice["id"]) == expected
    stt = (ROOT / "ru_atc" / "voice" / "stt.py").read_text(encoding="utf-8")
    for model in VOSK_MODELS:
        assert model["id"] in stt
        assert model["url"].startswith("https://alphacephei.com/vosk/models/")


def test_render_config_keeps_comments_and_one_voice():
    example = (ROOT / "config.example.yaml").read_text(encoding="utf-8")
    text = render_installed_config(example, "vosk-model-ru-0.42", "xenia")
    assert "vosk_model_path: models/vosk-model-ru-0.42" in text
    assert "silero_speaker: xenia" in text
    assert "Аэрофлот" in text
    for key in ("delivery", "ground", "tower", "radar", "approach", "control"):
        assert f"{key}: xenia" in text
    assert "baya" not in text.split("unit_voices:", 1)[1].split("edge_voice:", 1)[0]
    with pytest.raises(ValueError):
        render_installed_config(example, "vosk-model-ru-0.10", "aidar")


def test_generated_installer_data_matches_catalog(tmp_path):
    from installer.render_catalog import build

    fresh = build(tmp_path)
    folder = ROOT / "installer" / "generated"
    assert set(fresh) == {p.name for p in folder.iterdir() if p.is_file()}
    for name, text in fresh.items():
        on_disk = (folder / name).read_text(encoding="utf-8-sig")
        assert on_disk.replace("\r\n", "\n") == text.replace("\r\n", "\n")
    pas = fresh["catalog.pas"]
    assert ": array[" not in pas
    assert "function VoskId(" in pas and "function VoskCaption(" in pas
    assert "function SpeakerId(" in pas and "function SpeakerCaption(" in pas
    for model in VOSK_MODELS:
        assert model["url"] in pas
        assert model["caption"] in pas
    for voice in SILERO_VOICES:
        assert voice["caption"] in pas
    iss = (ROOT / "installer" / "ru-atc.iss").read_text(encoding="utf-8-sig")
    assert "AddRadioButton" in iss
    assert iss.count("AddGroup(") == 2
    assert "CreateOutputProgressPage" in iss
    assert "download_model.ps1" in iss
    assert "{tmp}\\vosk-model.zip" not in iss
    assert "DelTree(ExpandConstant('{app}\\cache')" in iss
    assert "Program Files" in iss
    assert "DirUnderProgramFiles(WizardDirValue)" in iss
    assert "StringChangeEx(U, '/', '\\', True)" in iss
    uninstall = iss.split("procedure CurUninstallStepChanged", 1)[1].split("procedure ", 1)[0]
    trees = [line for line in uninstall.splitlines() if "DelTree(" in line]
    assert len(trees) == 2
    assert all(("models" in line or "cache" in line) for line in trees)
    deinit = iss.split("procedure DeinitializeSetup", 1)[1].split("procedure ", 1)[0]
    assert "DeleteFile(VoskZipPath)" in deinit
    assert "InstallSucceeded" in deinit
    assert "ru-atc-write.tmp" in iss
    assert "VoskCaption(" in iss and "SpeakerCaption(" in iss
    assert "VoskIds[" not in iss and "VoskCaptions[" not in iss
    assert "config.yaml" in iss
    assert "CreateInputDirPage" in iss
    assert "x-plane_install_12.txt" in iss
    assert "Resources\\default data" in iss
    assert "set_xplane_path.ps1" in iss
    assert "MyVersionInfo" in iss
    ps1 = (ROOT / "installer" / "set_xplane_path.ps1").read_text(encoding="utf-8")
    assert "xplane_path" in ps1 and "UTF8Encoding" in ps1
    assert (ROOT / "installer" / "welcome.txt").is_file()
    assert (ROOT / "installer" / "extract_model.ps1").is_file()
    assert (ROOT / "installer" / "build.ps1").is_file()


def test_ensure_vosk_skips_ready_and_unknown(tmp_path, monkeypatch):
    ready = tmp_path / "vosk-model-small-ru-0.22"
    (ready / "am").mkdir(parents=True)
    calls = []
    monkeypatch.setattr("ru_atc.voice.download._download", lambda *a, **k: calls.append(a))
    assert ensure_vosk_model(ready) == ready
    assert calls == []
    unknown = tmp_path / "not-a-catalog-model"
    assert ensure_vosk_model(unknown) == unknown
    assert calls == []


def test_ensure_vosk_downloads_official_zip(tmp_path, monkeypatch):
    def fake(url, dest, reporthook=None):
        assert url == "https://alphacephei.com/vosk/models/vosk-model-small-ru-0.22.zip"
        with zipfile.ZipFile(dest, "w") as zf:
            zf.writestr("vosk-model-small-ru-0.22/am/final.mdl", b"x")
            zf.writestr("vosk-model-small-ru-0.22/conf/model.conf", b"x")

    monkeypatch.setattr("ru_atc.voice.download._download", fake)
    dest = tmp_path / "models" / "vosk-model-small-ru-0.22"
    got = ensure_vosk_model(dest)
    assert (got / "conf" / "model.conf").is_file()
    assert not (tmp_path / "models" / "vosk-model-small-ru-0.22.zip").exists()


def test_safe_extract_rejects_parent_path(tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("../evil.txt", b"no")
    buf.seek(0)
    with zipfile.ZipFile(buf) as zf:
        with pytest.raises(ModelDownloadError):
            safe_extract(zf, tmp_path)
    assert not (tmp_path.parent / "evil.txt").exists()
