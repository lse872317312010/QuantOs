"""Build synthetic packages so local research material never enters a test artifact."""

from pathlib import Path
from shutil import copyfile
from tarfile import open as open_tar
from zipfile import ZipFile

import pytest
from hatchling.build import build_sdist, build_wheel

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("target", ["wheel", "sdist"])
def test_data_package_ships_code_but_not_captures(tmp_path, monkeypatch, target):
    for name in ("pyproject.toml", ".gitignore"):
        copyfile(ROOT / name, tmp_path / name)
    modules = {
        "quantos/__init__.py",
        "bstocks_alpha/__init__.py",
        "quantos/data/__init__.py",
        "quantos/data/catalog.py",
        "quantos/data/adapter/model.py",
        "quantos/data/adapter/types.pyi",
    }
    excluded = {
        "data/source.csv",
        "src/bstocks_alpha/data/replay.py",
        "src/quantos/data/data/replay.py",
        "src/quantos/data/adapter/data/nested/replay.py",
        "src/quantos/data/adapter/data/types.pyi",
        "src/quantos/data/adapter/prices.csv",
        "src/quantos/data/adapter/statements.duckdb",
        "src/quantos/data/adapter/statement.html",
        "src/quantos/data/adapter/.env",
        "src/quantos/data/adapter/.venv/private.py",
    }
    sources = {"src/" + name for name in modules}
    for name in sources | excluded:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# synthetic fixture\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    out = tmp_path / "dist"
    out.mkdir()
    if target == "wheel":
        with ZipFile(out / build_wheel(str(out))) as package:
            members = {p for p in package.namelist() if ".dist-info/" not in p}
        assert members == modules
    else:
        with open_tar(out / build_sdist(str(out))) as package:
            members = {m.name.split("/", 1)[-1] for m in package if m.isfile()}
        assert sources <= members
        assert not (excluded & members)
