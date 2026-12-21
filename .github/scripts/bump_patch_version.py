"""仅为正式的 Python 项目版本递增补丁号."""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Iterable
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib


def _project_version(text: str) -> str:
    """只读取发布元数据，避免把其他工具的版本号当作项目版本."""
    version = tomllib.loads(text).get("project", {}).get("version")
    if not isinstance(version, str):
        raise ValueError("Missing [project].version")
    return version


def bump_patch(pyproject_path: Path) -> str:
    """递增项目的补丁号，保留工具及依赖配置.

    Args:
        pyproject_path: 项目元数据文件。

    Returns:
        新的正式版本号。

    Raises:
        ValueError: 当前项目为开发版、预发布版或无法定位版本字段。
    """
    text = pyproject_path.read_text(encoding="utf-8")
    version = _project_version(text)
    match = re.fullmatch(r"([0-9]+\.[0-9]+)\.([0-9]+)", version)
    if not match:
        raise ValueError("Automatic patch releases require a stable X.Y.Z project version")

    new_version = f"{match[1]}.{int(match[2]) + 1}"
    updated = re.sub(
        rf"""(?m)^(\s*version\s*=\s*["']){re.escape(version)}(["'])""",
        rf"\g<1>{new_version}\g<2>",
        text,
        count=1,
    )
    if _project_version(updated) != new_version:
        raise ValueError("Could not update [project].version unambiguously")
    pyproject_path.write_text(updated, encoding="utf-8", newline="\n")
    return new_version


def main(argv: Iterable[str] | None = None) -> int:
    """解析文件路径，输出新版本号并返回退出码."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--pyproject", default="pyproject.toml")
    args = parser.parse_args(list(argv) if argv is not None else None)

    print(bump_patch(Path(args.pyproject)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
