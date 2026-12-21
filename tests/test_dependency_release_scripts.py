"""验证自动补丁只改动基础运行时依赖和正式项目版本."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_script(name: str) -> ModuleType:
    """从项目内的发布脚本目录加载单个模块，不触发命令行入口."""
    path = ROOT / ".github" / "scripts" / name
    spec = importlib.util.spec_from_file_location(name.removesuffix(".py"), path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_sync_runtime_dependency_bounds_only_updates_project_dependencies(
    tmp_path: Path,
) -> None:
    script = _load_script("sync_runtime_dependency_bounds.py")
    pyproject = tmp_path / "pyproject.toml"
    lock = tmp_path / "uv.lock"

    pyproject.write_text(
        "\n".join(
            [
                "[project]",
                'version = "1.2.3"',
                "dependencies = [",
                '    "urllib3>=2.6.3",',
                '    "pytest>=9.0.2",',
                "]",
                "",
                "[project.optional-dependencies]",
                "edge = [",
                '    "dnspython>=2.8",',
                "]",
                "",
                "[dependency-groups]",
                "dev = [",
                '    "pygments>=2.19.2",',
                "]",
                "",
            ]
        ),
        encoding="utf-8",
    )
    lock.write_text(
        "\n".join(
            [
                "version = 1",
                "revision = 3",
                "",
                "[[package]]",
                'name = "urllib3"',
                'version = "2.7.0"',
                "",
                "[[package]]",
                'name = "pytest"',
                'version = "9.0.3"',
                "",
                "[[package]]",
                'name = "pygments"',
                'version = "2.20.0"',
                "",
                "[[package]]",
                'name = "dnspython"',
                'version = "2.8.1"',
                "",
            ]
        ),
        encoding="utf-8",
    )

    changed = script.sync_runtime_bounds(pyproject, lock)

    assert changed == ["urllib3: 2.6.3 -> 2.7.0", "pytest: 9.0.2 -> 9.0.3"]
    text = pyproject.read_text(encoding="utf-8")
    assert '"urllib3>=2.7.0",' in text
    assert '"pytest>=9.0.3",' in text
    assert '"pygments>=2.19.2",' in text
    assert '"dnspython>=2.8",' in text


def test_sync_runtime_dependency_bounds_ignores_dev_dependency_with_same_locked_update(
    tmp_path: Path,
) -> None:
    script = _load_script("sync_runtime_dependency_bounds.py")
    pyproject = tmp_path / "pyproject.toml"
    lock = tmp_path / "uv.lock"

    pyproject.write_text(
        "\n".join(
            [
                "[project]",
                'version = "1.2.3"',
                'dependencies = ["urllib3>=2.6.3"]',
                "",
                "[dependency-groups]",
                "dev = [",
                '    "pytest>=9.0.2",',
                "]",
                "",
            ]
        ),
        encoding="utf-8",
    )
    lock.write_text(
        "\n".join(
            [
                "version = 1",
                "revision = 3",
                "",
                "[[package]]",
                'name = "urllib3"',
                'version = "2.7.0"',
                "",
                "[[package]]",
                'name = "pytest"',
                'version = "9.0.3"',
                "",
            ]
        ),
        encoding="utf-8",
    )

    changed = script.sync_runtime_bounds(pyproject, lock)

    assert changed == []
    text = pyproject.read_text(encoding="utf-8")
    assert '"pytest>=9.0.2",' in text


def test_bump_patch_version(tmp_path: Path) -> None:
    script = _load_script("bump_patch_version.py")
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text('[project]\nversion = "1.2.3"\n', encoding="utf-8")

    new_version = script.bump_patch(pyproject)

    assert new_version == "1.2.4"
    assert 'version = "1.2.4"' in pyproject.read_text(encoding="utf-8")


def test_development_version_prevents_patch_release(tmp_path: Path) -> None:
    """开发版不能误用其他表中的正式版本号生成补丁."""
    script = _load_script("bump_patch_version.py")
    pyproject = tmp_path / "pyproject.toml"
    original = '[project]\nversion = "3.0.0.dev0"\n[tool.other]\nversion = "1.2.3"\n'
    pyproject.write_text(original, encoding="utf-8")

    with pytest.raises(ValueError):
        script.bump_patch(pyproject)
    assert pyproject.read_text(encoding="utf-8") == original


def test_dependency_release_notes_include_full_tag_diff() -> None:
    script = _load_script("dependency_release_notes.py")

    old_pyproject = {
        "project": {
            "name": "riotmanifest",
            "dependencies": [
                "aiohttp>=3.13.3",
                "league-tools>=1.1.2",
                "urllib3>=2.5.0",
            ],
            "optional-dependencies": {"edge": ["dnspython>=2.8"]},
        },
        "dependency-groups": {"dev": ["pytest>=9.0.2"]},
    }
    new_pyproject = {
        "project": {
            "name": "riotmanifest",
            "dependencies": [
                "aiohttp>=3.14.1",
                "league-tools>=1.1.4",
                "urllib3>=2.7.0",
            ],
            "optional-dependencies": {"edge": ["dnspython>=2.8.1"]},
        },
        "dependency-groups": {"dev": ["pytest>=9.0.3"]},
    }
    old_lock = {
        "package": [
            {"name": "riotmanifest", "version": "2.4.0"},
            {"name": "aiohttp", "version": "3.13.3"},
            {"name": "league-tools", "version": "1.1.2"},
            {"name": "urllib3", "version": "2.6.3"},
            {"name": "pytest", "version": "9.0.2"},
            {"name": "pygments", "version": "2.19.2"},
            {"name": "dnspython", "version": "2.8.0"},
        ],
    }
    new_lock = {
        "package": [
            {"name": "riotmanifest", "version": "2.4.1"},
            {"name": "aiohttp", "version": "3.14.1"},
            {"name": "league-tools", "version": "1.1.4"},
            {"name": "urllib3", "version": "2.7.0"},
            {"name": "pytest", "version": "9.0.3"},
            {"name": "pygments", "version": "2.20.0"},
            {"name": "dnspython", "version": "2.8.1"},
        ],
    }

    notes = script.build_release_notes(old_pyproject, old_lock, new_pyproject, new_lock)

    assert "`aiohttp`: `>=3.13.3` -> `>=3.14.1`" in notes
    assert "`league-tools`: `>=1.1.2` -> `>=1.1.4`" in notes
    assert "`urllib3`: `>=2.5.0` -> `>=2.7.0`" in notes
    assert "`pytest`: `>=9.0.2` -> `>=9.0.3`" in notes
    assert "`pygments`: `2.19.2` -> `2.20.0`" in notes
    assert "riotmanifest`: `2.4.0` -> `2.4.1" not in notes
    assert "### Optional dependencies (edge)\n- `dnspython`: `>=2.8` -> `>=2.8.1`" in notes
    assert notes.count("`dnspython`") == 1
