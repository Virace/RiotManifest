"""将基础安装的运行时依赖下限同步至 uv.lock."""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Iterable
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - exercised on Python 3.10
    import tomli as tomllib


DEPENDENCY_LINE_RE = re.compile(
    r'(?P<prefix>\s*")'
    r"(?P<name>[A-Za-z0-9_.-]+)"
    r"(?P<specifier>>=)"
    r'(?P<version>[^",\s]+)'
    r"(?P<suffix>.*)$"
)
SECTION_RE = re.compile(r"^\[(?P<section>[A-Za-z0-9_.-]+)]\s*$")


def _normalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _version_key(version: str) -> tuple[int | str, ...]:
    parts: list[int | str] = []
    for part in re.split(r"[.+-]", version):
        if part.isdigit():
            parts.append(int(part))
        else:
            parts.append(part)
    return tuple(parts)


def _locked_versions(lock_path: Path) -> dict[str, str]:
    """只同步所有目标环境共用的版本，避免用单一平台的版本抬高下限."""
    data = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    versions: dict[str, set[str]] = {}
    for package in data.get("package", []):
        name = package.get("name")
        version = package.get("version")
        if isinstance(name, str) and isinstance(version, str):
            versions.setdefault(_normalize_name(name), set()).add(version)
    return {name: next(iter(values)) for name, values in versions.items() if len(values) == 1}


def sync_runtime_bounds(pyproject_path: Path, lock_path: Path) -> list[str]:
    """只修改基础运行时依赖，保留可选、开发和构建依赖的版本约束.

    Args:
        pyproject_path: 项目元数据文件。
        lock_path: uv 锁文件。

    Returns:
        本轮修改的依赖及其新旧版本。
    """
    lines = pyproject_path.read_text(encoding="utf-8").splitlines(keepends=True)
    locked = _locked_versions(lock_path)
    changed: list[str] = []
    output_lines: list[str] = []
    section: str | None = None
    in_project_dependencies = False

    for line in lines:
        stripped = line.strip()
        section_match = SECTION_RE.match(stripped)
        if section_match:
            section = section_match.group("section")
            in_project_dependencies = False

        if section == "project" and re.match(r"^dependencies\s*=\s*\[$", stripped):
            in_project_dependencies = True
            output_lines.append(line)
            continue

        if in_project_dependencies and stripped == "]":
            in_project_dependencies = False
            output_lines.append(line)
            continue

        if not in_project_dependencies:
            output_lines.append(line)
            continue

        newline = "\n" if line.endswith("\n") else ""
        content = line[:-1] if newline else line
        match = DEPENDENCY_LINE_RE.match(content)
        if not match:
            output_lines.append(line)
            continue

        raw_name = match.group("name")
        normalized = _normalize_name(raw_name)
        current_version = match.group("version")
        locked_version = locked.get(normalized)

        if locked_version is not None and _version_key(locked_version) > _version_key(current_version):
            output_lines.append(f"{match.group('prefix')}{raw_name}>={locked_version}{match.group('suffix')}{newline}")
            changed.append(f"{raw_name}: {current_version} -> {locked_version}")
        else:
            output_lines.append(line)

    if changed:
        # 自动发补丁前按 TOML 结构复核实际改动，避免误改 extra 和构建后端。
        updated = "".join(output_lines)
        old = tomllib.loads("".join(lines))
        new = tomllib.loads(updated)
        old["project"].pop("dependencies")
        new["project"].pop("dependencies")
        if old != new:
            raise ValueError("Refusing to modify fields outside [project].dependencies")
        pyproject_path.write_text(updated, encoding="utf-8", newline="\n")

    return changed


def main(argv: Iterable[str] | None = None) -> int:
    """Run the runtime dependency bound sync command."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--pyproject", default="pyproject.toml")
    parser.add_argument("--lock", default="uv.lock")
    args = parser.parse_args(list(argv) if argv is not None else None)

    changed = sync_runtime_bounds(Path(args.pyproject), Path(args.lock))
    for item in changed:
        print(item)
    return 0


if __name__ == "__main__":
    sys.exit(main())
