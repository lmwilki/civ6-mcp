"""UTF-8 files must not be read with the locale's default encoding.

On Windows the default is the ANSI code page (GBK, Shift-JIS, ...), which
cannot decode UTF-8 text outside ASCII. The tests simulate such a locale by
making GBK the default for reads that do not name an encoding.
"""

from __future__ import annotations

import builtins
import importlib.metadata
import os
import tomllib
from pathlib import Path

from civ_mcp import game_launcher, version

REPO_ROOT = Path(__file__).resolve().parent.parent
LOCALE_ENCODING = "gbk"


def _read_text_with_locale_default(self, encoding=None, errors=None, newline=None):
    return self.read_bytes().decode(encoding or LOCALE_ENCODING, errors or "strict")


def _open_with_locale_default(file, mode="r", *args, **kwargs):
    if "b" not in mode and not args[1:2] and kwargs.get("encoding") is None:
        kwargs["encoding"] = LOCALE_ENCODING
    return builtins.open(file, mode, *args, **kwargs)


def test_pyproject_is_not_ascii() -> None:
    # The premise of the version test: the file really does need UTF-8.
    raw = (REPO_ROOT / "pyproject.toml").read_bytes()
    assert not raw.isascii()
    raw.decode("utf-8")


def test_version_fallback_reads_pyproject_as_utf8(monkeypatch) -> None:
    def not_installed(name: str) -> str:
        raise importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib.metadata, "version", not_installed)
    monkeypatch.setattr(Path, "read_text", _read_text_with_locale_default)

    expected = tomllib.loads(
        (REPO_ROOT / "pyproject.toml").read_bytes().decode("utf-8")
    )["project"]["version"]
    assert version._get_version() == expected


def test_steam_library_with_non_ascii_path_is_found(monkeypatch, tmp_path) -> None:
    library = tmp_path / "游戏库"
    exe = (
        library
        / "steamapps"
        / "common"
        / "Sid Meier's Civilization VI"
        / "Base"
        / "Binaries"
        / "Win64Steam"
        / "CivilizationVI_DX12.exe"
    )
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")

    steamapps = tmp_path / "Program Files" / "Steam" / "steamapps"
    steamapps.mkdir(parents=True)
    escaped = str(library).replace("\\", "\\\\")
    (steamapps / "libraryfolders.vdf").write_text(
        '"libraryfolders"\n{\n\t"0"\n\t{\n'
        f'\t\t"path"\t\t"{escaped}"\n'
        f'\t\t"apps"\n\t\t{{\n\t\t\t"{game_launcher.STEAM_APP_ID}"\t\t"1"\n\t\t}}\n'
        "\t}\n}\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path / "Program Files"))
    monkeypatch.setattr(game_launcher, "open", _open_with_locale_default, raising=False)

    found = game_launcher._find_game_exe_win32()
    assert found is not None
    assert os.path.samefile(found, exe)
