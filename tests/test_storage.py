"""Куда программа пишет кэш, модели и журналы: папка установки, не профиль."""
import errno
import os
import sys
from pathlib import Path

import pytest

from ru_atc.config import (
    app_root,
    huggingface_cache_dir,
    huggingface_hub_explicit,
    prepare_runtime_caches,
    resolve_path,
    torch_cache_dir,
    whisper_download_root,
)
from ru_atc.navdata.xplane import _relocate_file, cache_path
from ru_atc.xplane_install import legacy_user_data_dir, user_data_dir

ROOT = Path(__file__).resolve().parents[1]
_CACHE_ENV = (
    "TORCH_HOME",
    "HF_HOME",
    "HF_HUB_CACHE",
    "HUGGINGFACE_HUB_CACHE",
    "TRANSFORMERS_CACHE",
    "XDG_CACHE_HOME",
    "RU_ATC_DATA",
    "XDG_DATA_HOME",
    "LOCALAPPDATA",
)


@pytest.fixture
def cache_env(monkeypatch):
    """Снять чужие переменные кеша и вернуть их после теста."""
    for key in _CACHE_ENV:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    return monkeypatch


def test_app_root_frozen_is_exe_dir(tmp_path, cache_env):
    exe_dir = tmp_path / "Games" / "RU ATC"
    exe_dir.mkdir(parents=True)
    exe = exe_dir / "RU-ATC.exe"
    exe.write_bytes(b"MZ")
    cache_env.setattr(sys, "frozen", True, raising=False)
    cache_env.setattr(sys, "executable", str(exe))
    assert app_root() == exe_dir
    assert resolve_path("logs") == exe_dir / "logs"
    assert resolve_path("models/vosk-model-small-ru-0.22") == (
        exe_dir / "models" / "vosk-model-small-ru-0.22"
    )
    assert torch_cache_dir() == exe_dir / "models" / "torch"
    assert huggingface_cache_dir() == exe_dir / "cache" / "huggingface"


def test_source_paths_stay_in_repo(cache_env):
    assert app_root() == ROOT
    existed = (ROOT / "cache").exists()
    assert user_data_dir() == ROOT / "cache"
    assert resolve_path("logs") == ROOT / "logs"
    if not existed:
        assert not (ROOT / "cache").exists()


def test_prepare_runtime_caches_use_install_dir(tmp_path, cache_env):
    install = tmp_path / "install"
    cache_env.setattr("ru_atc.config.app_root", lambda: install)
    problems = prepare_runtime_caches()
    assert problems == []
    assert Path(os.environ["TORCH_HOME"]) == install / "models" / "torch"
    assert Path(os.environ["HF_HOME"]) == install / "cache" / "huggingface"
    assert Path(os.environ["HF_HUB_CACHE"]) == install / "cache" / "huggingface" / "hub"
    assert Path(os.environ["HUGGINGFACE_HUB_CACHE"]) == install / "cache" / "huggingface" / "hub"
    assert Path(os.environ["XDG_CACHE_HOME"]) == install / "cache"
    assert (install / "models" / "torch").is_dir()
    assert whisper_download_root() == install / "models" / "whisper"
    assert not huggingface_hub_explicit()


def test_explicit_torch_and_hf_home_win(tmp_path, cache_env):
    install = tmp_path / "install"
    custom_torch = tmp_path / "custom-torch"
    custom_hf = tmp_path / "custom-hf"
    cache_env.setenv("TORCH_HOME", str(custom_torch))
    cache_env.setenv("HF_HOME", str(custom_hf))
    cache_env.setattr("ru_atc.config.app_root", lambda: install)
    prepare_runtime_caches()
    assert os.environ["TORCH_HOME"] == str(custom_torch)
    assert os.environ["HF_HOME"] == str(custom_hf)
    assert "HF_HUB_CACHE" not in os.environ
    assert not (install / "models" / "torch").exists()
    assert whisper_download_root() is None
    assert huggingface_hub_explicit()


def test_explicit_xdg_cache_home_wins(tmp_path, cache_env):
    install = tmp_path / "install"
    cache_env.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    cache_env.setattr("ru_atc.config.app_root", lambda: install)
    prepare_runtime_caches()
    assert os.environ["XDG_CACHE_HOME"] == str(tmp_path / "xdg")
    assert Path(os.environ["TORCH_HOME"]) == install / "models" / "torch"


def test_legacy_profile_ignores_ru_atc_data(tmp_path, cache_env):
    cache_env.setenv("RU_ATC_DATA", str(tmp_path / "explicit"))
    cache_env.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    cache_env.setattr(sys, "platform", "linux")
    assert legacy_user_data_dir() == tmp_path / "xdg" / "ru-atc"
    assert user_data_dir() == tmp_path / "explicit"

    cache_env.setattr(sys, "platform", "win32")
    cache_env.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    cache_env.delenv("RU_ATC_DATA")
    assert legacy_user_data_dir() == tmp_path / "local" / "RU ATC"


def test_cache_path_moves_legacy_sqlite(tmp_path, cache_env):
    install = tmp_path / "install"
    legacy = tmp_path / "profile" / "RU ATC"
    legacy.mkdir(parents=True)
    src = legacy / "navdata.sqlite"
    src.write_bytes(b"sqlite-data")
    (legacy / "navdata.sqlite-journal").write_bytes(b"journal")
    (legacy / "notes.txt").write_bytes(b"keep-me")
    cache_env.setattr("ru_atc.config.app_root", lambda: install)
    cache_env.setattr("ru_atc.navdata.xplane.legacy_user_data_dir", lambda: legacy)
    dest = cache_path({})
    assert dest == install / "cache" / "navdata.sqlite"
    assert dest.read_bytes() == b"sqlite-data"
    assert not src.exists()
    assert (install / "cache" / "navdata.sqlite-journal").read_bytes() == b"journal"
    assert (legacy / "notes.txt").read_bytes() == b"keep-me"
    assert not (legacy / "navdata.sqlite-journal").exists()


def test_existing_cache_is_not_replaced_and_legacy_stays(tmp_path, cache_env):
    install = tmp_path / "install"
    legacy = tmp_path / "profile"
    legacy.mkdir()
    src = legacy / "navdata.sqlite"
    src.write_bytes(b"old")
    dest = install / "cache" / "navdata.sqlite"
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"new")
    cache_env.setattr("ru_atc.config.app_root", lambda: install)
    cache_env.setattr("ru_atc.navdata.xplane.legacy_user_data_dir", lambda: legacy)
    assert cache_path({}).read_bytes() == b"new"
    assert src.read_bytes() == b"old"


def test_failed_move_keeps_legacy_file(tmp_path, cache_env):
    install = tmp_path / "install"
    legacy = tmp_path / "profile"
    legacy.mkdir()
    src = legacy / "navdata.sqlite"
    src.write_bytes(b"old-db")
    cache_env.setattr("ru_atc.config.app_root", lambda: install)
    cache_env.setattr("ru_atc.navdata.xplane.legacy_user_data_dir", lambda: legacy)

    def boom(_src, _dest):
        raise OSError("диск занят")

    cache_env.setattr("ru_atc.navdata.xplane._relocate_file", boom)
    dest = cache_path({})
    assert dest == install / "cache" / "navdata.sqlite"
    assert not dest.exists()
    assert src.read_bytes() == b"old-db"


def test_explicit_cache_dir_and_env_skip_migration(tmp_path, cache_env):
    install = tmp_path / "install"
    legacy = tmp_path / "profile"
    legacy.mkdir()
    src = legacy / "navdata.sqlite"
    src.write_bytes(b"old")
    cache_env.setattr("ru_atc.config.app_root", lambda: install)
    cache_env.setattr("ru_atc.navdata.xplane.legacy_user_data_dir", lambda: legacy)

    cache_env.setenv("RU_ATC_DATA", str(tmp_path / "envdata"))
    assert cache_path({}) == tmp_path / "envdata" / "navdata.sqlite"
    assert src.read_bytes() == b"old"
    cache_env.delenv("RU_ATC_DATA")

    custom = tmp_path / "custom"
    assert cache_path({"navdata": {"cache_dir": str(custom)}}) == custom / "navdata.sqlite"
    assert cache_path({"navdata": {"cache_dir": str(custom / "mine.sqlite")}}) == custom / "mine.sqlite"
    assert cache_path({"navdata": {"cache_dir": "relative/nav.sqlite"}}) == install / "relative" / "nav.sqlite"
    assert src.read_bytes() == b"old"
    assert not (install / "cache" / "navdata.sqlite").exists()


def test_relocate_copies_when_rename_crosses_devices(tmp_path, cache_env):
    src = tmp_path / "a" / "navdata.sqlite"
    src.parent.mkdir()
    src.write_bytes(b"abc")
    dest = tmp_path / "b" / "navdata.sqlite"
    real_replace = os.replace
    calls = {"n": 0}

    def replace(src_p, dest_p):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError(errno.EXDEV, "cross")
        return real_replace(src_p, dest_p)

    cache_env.setattr("ru_atc.navdata.xplane.os.replace", replace)
    _relocate_file(src, dest)
    assert dest.read_bytes() == b"abc"
    assert not src.exists()
    assert not Path(str(dest) + ".migrating").exists()


def test_frozen_nav_cache_follows_exe_and_moves_legacy(tmp_path, cache_env):
    exe_dir = tmp_path / "D" / "RU ATC"
    exe_dir.mkdir(parents=True)
    exe = exe_dir / "RU-ATC.exe"
    exe.write_bytes(b"MZ")
    legacy = tmp_path / "Local" / "RU ATC"
    legacy.mkdir(parents=True)
    (legacy / "navdata.sqlite").write_bytes(b"db")
    cache_env.setattr(sys, "frozen", True, raising=False)
    cache_env.setattr(sys, "executable", str(exe))
    cache_env.setattr("ru_atc.navdata.xplane.legacy_user_data_dir", lambda: legacy)
    prepare_runtime_caches()
    assert Path(os.environ["TORCH_HOME"]) == exe_dir / "models" / "torch"
    assert cache_path({}) == exe_dir / "cache" / "navdata.sqlite"
    assert (exe_dir / "cache" / "navdata.sqlite").read_bytes() == b"db"
    assert not (legacy / "navdata.sqlite").exists()


def test_download_script_writes_to_dest_not_temp():
    text = (ROOT / "installer" / "download_model.ps1").read_text(encoding="utf-8-sig")
    assert "System.Net.WebClient" in text
    assert "DownloadFile" in text
    assert ".part" in text
    assert "HTTPS_PROXY" in text
    assert "https://" in text
    # "$Dest.part" в двойных кавычках — обращение к свойству, путь получается пустым.
    assert '"$Dest.part"' not in text
    assert '"${Dest}.part"' in text
    assert "$env:TEMP" not in text
    assert "GetTempFileName" not in text
    iss = (ROOT / "installer" / "ru-atc.iss").read_text(encoding="utf-8-sig")
    assert "VoskZipFile" in iss
    assert "{app}\\models\\" in iss
    assert "DirUnderProgramFiles(WizardDirValue)" in iss


def test_prepare_runtime_caches_is_stable(tmp_path, cache_env):
    install = tmp_path / "install"
    cache_env.setattr("ru_atc.config.app_root", lambda: install)
    assert prepare_runtime_caches() == []
    assert prepare_runtime_caches() == []
    assert Path(os.environ["HF_HOME"]) == install / "cache" / "huggingface"
    assert Path(os.environ["HF_HUB_CACHE"]) == install / "cache" / "huggingface" / "hub"
    assert Path(os.environ["HUGGINGFACE_HUB_CACHE"]) == install / "cache" / "huggingface" / "hub"
    assert Path(os.environ["XDG_CACHE_HOME"]) == install / "cache"
    assert not huggingface_hub_explicit()
    assert whisper_download_root() == install / "models" / "whisper"


@pytest.mark.parametrize("key", ["HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE"])
def test_explicit_hub_cache_wins(tmp_path, cache_env, key):
    install = tmp_path / "install"
    custom = tmp_path / "hub cache"
    cache_env.setenv(key, str(custom))
    cache_env.setattr("ru_atc.config.app_root", lambda: install)
    prepare_runtime_caches()
    assert os.environ[key] == str(custom)
    assert "HF_HOME" not in os.environ
    assert whisper_download_root() is None
    assert huggingface_hub_explicit()
    assert Path(os.environ["TORCH_HOME"]) == install / "models" / "torch"
    assert Path(os.environ["XDG_CACHE_HOME"]) == install / "cache"


def test_transformers_cache_and_blank_env_and_xdg(tmp_path, cache_env):
    install = tmp_path / "install"
    custom_tf = tmp_path / "tf cache"
    cache_env.setenv("TRANSFORMERS_CACHE", str(custom_tf))
    cache_env.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    for key in ("TORCH_HOME", "HF_HOME", "HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE"):
        cache_env.setenv(key, "   ")
    cache_env.setattr("ru_atc.config.app_root", lambda: install)
    prepare_runtime_caches()
    assert os.environ["TRANSFORMERS_CACHE"] == str(custom_tf)
    assert os.environ["XDG_CACHE_HOME"] == str(tmp_path / "xdg")
    assert Path(os.environ["HF_HOME"]) == install / "cache" / "huggingface"
    assert Path(os.environ["TORCH_HOME"]) == install / "models" / "torch"
    assert whisper_download_root() == install / "models" / "whisper"


def test_equivalent_hf_path_is_not_an_override(tmp_path, cache_env):
    install = tmp_path / "install"
    cache_env.setattr("ru_atc.config.app_root", lambda: install)
    hf = install / "cache" / "huggingface"
    cache_env.setenv("HF_HOME", str(hf.parent / "other" / ".." / "huggingface"))
    prepare_runtime_caches()
    assert not huggingface_hub_explicit()
    assert Path(os.environ["HF_HOME"]) == hf
    assert whisper_download_root() == install / "models" / "whisper"


def test_same_path_ignores_case_when_resolve_fails(tmp_path, cache_env):
    from ru_atc.config import _same_path

    def boom(self, strict=False):
        raise OSError("denied")

    cache_env.setattr(Path, "resolve", boom)
    cache_env.setattr(os.path, "normcase", lambda p: str(p).replace("/", "\\").lower())
    left = str(tmp_path / "Иван" / "RU ATC" / "Cache")
    right = Path(str(tmp_path / "иван" / "ru atc" / "cache"))
    assert _same_path(left, right)
    assert not _same_path(str(tmp_path / "другой"), right)


def test_unwritable_install_dir_does_not_fall_back_to_profile(tmp_path, cache_env):
    install = tmp_path / "Program Files" / "RU ATC"
    cache_env.setattr("ru_atc.config.app_root", lambda: install)

    def deny(self, mode=0o777, parents=False, exist_ok=False):
        raise PermissionError(13, "Access is denied", str(self))

    cache_env.setattr(Path, "mkdir", deny)
    problems = prepare_runtime_caches()
    assert problems
    assert all(str(install) in item for item in problems)
    assert os.environ["TORCH_HOME"] == str(install / "models" / "torch")
    assert os.environ["HF_HOME"] == str(install / "cache" / "huggingface")
    assert os.environ["HF_HUB_CACHE"] == str(install / "cache" / "huggingface" / "hub")
    assert os.environ["XDG_CACHE_HOME"] == str(install / "cache")
    home = str(Path.home())
    for key in ("TORCH_HOME", "HF_HOME", "XDG_CACHE_HOME"):
        assert not os.environ[key].startswith(home)


def test_spaces_and_non_ascii_install_paths(tmp_path, cache_env):
    install = tmp_path / "Пользователи" / "Иван Петров" / "RU ATC"
    legacy = tmp_path / "AppData" / "Локальные" / "RU ATC"
    legacy.mkdir(parents=True)
    payload = "навигация".encode()
    (legacy / "navdata.sqlite").write_bytes(payload)
    (legacy / "navdata.sqlite-wal").write_bytes(b"wal")
    (legacy / "заметки.txt").write_bytes("не трогать".encode())
    cache_env.setattr("ru_atc.config.app_root", lambda: install)
    cache_env.setattr("ru_atc.navdata.xplane.legacy_user_data_dir", lambda: legacy)
    assert prepare_runtime_caches() == []
    assert Path(os.environ["TORCH_HOME"]) == install / "models" / "torch"
    assert (install / "models" / "torch").is_dir()
    assert "Иван Петров" in os.environ["HF_HOME"]
    dest = cache_path({})
    assert dest == install / "cache" / "navdata.sqlite"
    assert dest.read_bytes() == payload
    assert (install / "cache" / "navdata.sqlite-wal").read_bytes() == b"wal"
    assert (legacy / "заметки.txt").read_bytes() == "не трогать".encode()
    assert not (legacy / "navdata.sqlite").exists()


def test_migrate_same_path_keeps_the_only_copy(tmp_path, cache_env):
    from ru_atc.navdata.xplane import migrate_legacy_nav_cache

    folder = tmp_path / "RU ATC"
    folder.mkdir()
    src = folder / "navdata.sqlite"
    src.write_bytes(b"only-copy")
    cache_env.setattr("ru_atc.navdata.xplane.legacy_user_data_dir", lambda: folder)
    migrate_legacy_nav_cache(src)
    assert src.read_bytes() == b"only-copy"


def test_second_cache_path_does_not_replace_moved_file(tmp_path, cache_env):
    install = tmp_path / "install"
    legacy = tmp_path / "profile"
    legacy.mkdir()
    src = legacy / "navdata.sqlite"
    src.write_bytes(b"db")
    cache_env.setattr("ru_atc.config.app_root", lambda: install)
    cache_env.setattr("ru_atc.navdata.xplane.legacy_user_data_dir", lambda: legacy)
    first = cache_path({})
    assert first.read_bytes() == b"db"
    src.write_bytes(b"newer")
    assert cache_path({}).read_bytes() == b"db"
    assert src.read_bytes() == b"newer"


def test_failed_sidecar_keeps_database_in_place(tmp_path, cache_env):
    install = tmp_path / "install"
    legacy = tmp_path / "profile"
    legacy.mkdir()
    src = legacy / "navdata.sqlite"
    src.write_bytes(b"db")
    wal = legacy / "navdata.sqlite-wal"
    wal.write_bytes(b"wal")
    journal = legacy / "navdata.sqlite-journal"
    journal.write_bytes(b"journal")
    cache_env.setattr("ru_atc.config.app_root", lambda: install)
    cache_env.setattr("ru_atc.navdata.xplane.legacy_user_data_dir", lambda: legacy)

    def flaky(src_p, _dest):
        if str(src_p).endswith("-wal"):
            raise OSError("wal busy")
        raise AssertionError("sqlite не должен переноситься, пока журнал не уехал")

    cache_env.setattr("ru_atc.navdata.xplane._relocate_file", flaky)
    dest = cache_path({})
    assert not dest.exists()
    assert src.read_bytes() == b"db"
    assert wal.read_bytes() == b"wal"
    assert journal.read_bytes() == b"journal"
    assert not (install / "cache").exists() or not any((install / "cache").iterdir())


def test_main_moves_when_sidecar_already_at_destination(tmp_path, cache_env):
    install = tmp_path / "install"
    legacy = tmp_path / "profile"
    legacy.mkdir()
    (legacy / "navdata.sqlite").write_bytes(b"db")
    dest_wal = install / "cache" / "navdata.sqlite-wal"
    dest_wal.parent.mkdir(parents=True)
    dest_wal.write_bytes(b"wal-kept")
    cache_env.setattr("ru_atc.config.app_root", lambda: install)
    cache_env.setattr("ru_atc.navdata.xplane.legacy_user_data_dir", lambda: legacy)
    dest = cache_path({})
    assert dest.read_bytes() == b"db"
    assert dest_wal.read_bytes() == b"wal-kept"
    assert not (legacy / "navdata.sqlite").exists()


def test_short_cross_device_copy_keeps_source(tmp_path, cache_env):
    src = tmp_path / "Пользователь" / "a" / "navdata.sqlite"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"abcdef")
    dest = tmp_path / "RU ATC" / "cache" / "navdata.sqlite"
    real_replace = os.replace

    def replace(src_p, dest_p):
        if Path(src_p) == src:
            err = OSError("cross")
            err.errno = errno.EXDEV
            raise err
        return real_replace(src_p, dest_p)

    def short_copy(s, d, *args, **kwargs):
        Path(d).parent.mkdir(parents=True, exist_ok=True)
        Path(d).write_bytes(b"abc")

    cache_env.setattr("ru_atc.navdata.xplane.os.replace", replace)
    cache_env.setattr("ru_atc.navdata.xplane.shutil.copy2", short_copy)
    with pytest.raises(OSError, match="не совпала"):
        _relocate_file(src, dest)
    assert src.read_bytes() == b"abcdef"
    assert not dest.exists()
    assert not Path(str(dest) + ".migrating").exists()


def test_winerror_not_same_device_copies(tmp_path, cache_env):
    src = tmp_path / "a" / "navdata.sqlite"
    src.parent.mkdir()
    payload = "данные".encode()
    src.write_bytes(payload)
    dest = tmp_path / "b" / "RU ATC" / "navdata.sqlite"
    real_replace = os.replace
    calls = {"n": 0}

    def replace(src_p, dest_p):
        calls["n"] += 1
        if calls["n"] == 1:
            err = OSError("not same device")
            err.errno = 22
            err.winerror = 17
            raise err
        return real_replace(src_p, dest_p)

    cache_env.setattr("ru_atc.navdata.xplane.os.replace", replace)
    _relocate_file(src, dest)
    assert dest.read_bytes() == payload
    assert not src.exists()
    assert not Path(str(dest) + ".migrating").exists()


def test_permission_error_does_not_copy_or_delete(tmp_path, cache_env):
    src = tmp_path / "a" / "navdata.sqlite"
    src.parent.mkdir()
    src.write_bytes(b"keep")
    dest = tmp_path / "b" / "navdata.sqlite"

    def replace(_src_p, _dest_p):
        raise PermissionError(13, "denied")

    cache_env.setattr("ru_atc.navdata.xplane.os.replace", replace)
    with pytest.raises(PermissionError):
        _relocate_file(src, dest)
    assert src.read_bytes() == b"keep"
    assert not dest.exists()
    assert not Path(str(dest) + ".migrating").exists()


def test_relocate_keeps_source_when_delete_fails(tmp_path, cache_env):
    src = tmp_path / "a" / "navdata.sqlite"
    src.parent.mkdir()
    src.write_bytes(b"abc")
    dest = tmp_path / "b" / "navdata.sqlite"
    real_replace = os.replace
    real_unlink = Path.unlink

    def replace(src_p, dest_p):
        if Path(src_p) == src:
            err = OSError("cross")
            err.errno = errno.EXDEV
            raise err
        return real_replace(src_p, dest_p)

    def unlink(self, missing_ok=False):
        if self == src:
            raise OSError("busy")
        return real_unlink(self, missing_ok=missing_ok)

    cache_env.setattr("ru_atc.navdata.xplane.os.replace", replace)
    cache_env.setattr(Path, "unlink", unlink)
    _relocate_file(src, dest)
    assert dest.read_bytes() == b"abc"
    assert src.read_bytes() == b"abc"


def test_voice_cache_env_is_set_before_heavy_imports():
    stt = (ROOT / "ru_atc" / "voice" / "stt.py").read_text(encoding="utf-8")
    whisper = stt.split("class WhisperSTT", 1)[1].split("def transcribe", 1)[0]
    assert whisper.index("download_root = whisper_download_root()") < whisper.index("prepare_runtime_caches()")
    assert whisper.index("prepare_runtime_caches()") < whisper.index("from faster_whisper import")
    tts = (ROOT / "ru_atc" / "voice" / "tts.py").read_text(encoding="utf-8")
    silero = tts.split("class SileroTTS", 1)[1].split("def synth", 1)[0]
    assert silero.index("_prepare_torch_cache") < silero.index("import torch")
    app = (ROOT / "ru_atc" / "app.py").read_text(encoding="utf-8")
    smoke = app.split("def smoke_check", 1)[1].split("def fmt_state", 1)[0]
    assert smoke.index("prepare_runtime_caches") < smoke.index('"torch"')
    main = app.split("def main", 1)[1]
    assert main.index("prepare_runtime_caches") < main.index("load_config")
