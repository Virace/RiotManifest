"""根据发布标签间的元数据与锁文件生成依赖更新说明."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - exercised on Python 3.10
    import tomli as tomllib


WORKTREE_REF = "WORKTREE"


def _normalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _dependency_name(dependency: str) -> str:
    match = re.match(r"\s*([A-Za-z0-9_.-]+)", dependency)
    if match is None:
        return dependency
    return _normalize_name(match.group(1))


def _dependency_map(dependencies: Iterable[str]) -> dict[str, str]:
    return {_dependency_name(dependency): dependency for dependency in dependencies}


def _lock_versions(lock: dict[str, Any]) -> dict[str, str]:
    versions: dict[str, str] = {}
    for package in lock.get("package", []):
        if not isinstance(package, dict):
            continue
        name = package.get("name")
        version = package.get("version")
        if isinstance(name, str) and isinstance(version, str):
            versions[_normalize_name(name)] = version
    return versions


def _display_name(
    name: str,
    old_dependencies: dict[str, str],
    new_dependencies: dict[str, str],
) -> str:
    dependency = new_dependencies.get(name) or old_dependencies.get(name)
    if dependency is None:
        return name
    match = re.match(r"\s*([A-Za-z0-9_.-]+)", dependency)
    return match.group(1) if match is not None else name


def _display_requirement(dependency: str) -> str:
    requirement = re.sub(r"^\s*[A-Za-z0-9_.-]+(?:\[[^\]]+\])?\s*", "", dependency)
    return requirement or dependency


def _dependency_lines(
    old_dependencies: dict[str, str],
    new_dependencies: dict[str, str],
    old_versions: dict[str, str],
    new_versions: dict[str, str],
) -> list[str]:
    lines: list[str] = []
    for name in sorted(set(old_dependencies) | set(new_dependencies)):
        old_spec = old_dependencies.get(name)
        new_spec = new_dependencies.get(name)
        old_version = old_versions.get(name)
        new_version = new_versions.get(name)
        if old_spec == new_spec and old_version == new_version:
            continue

        display_name = _display_name(name, old_dependencies, new_dependencies)
        if old_spec is None:
            line = f"- `{display_name}`: added `{_display_requirement(new_spec or '')}`"
        elif new_spec is None:
            line = f"- `{display_name}`: removed `{_display_requirement(old_spec)}`"
        elif old_spec == new_spec:
            line = f"- `{display_name}`: `{_display_requirement(old_spec)}`"
        else:
            line = f"- `{display_name}`: `{_display_requirement(old_spec)}` -> `{_display_requirement(new_spec)}`"

        if old_spec and new_spec and old_version != new_version and old_version is not None and new_version is not None:
            line = f"{line} (locked `{old_version}` -> `{new_version}`)"
        lines.append(line)
    return lines


def build_release_notes(
    old_pyproject: dict[str, Any],
    old_lock: dict[str, Any],
    new_pyproject: dict[str, Any],
    new_lock: dict[str, Any],
    *,
    other_sections: dict[str, list[str]] | None = None,
) -> str:
    """按基础、可选、构建、开发和间接依赖分别生成 Markdown 发布说明.

    Args:
        old_pyproject: 上次发布的项目元数据。
        old_lock: 上次发布的 uv 锁文件。
        new_pyproject: 待发布的项目元数据。
        new_lock: 待发布的 uv 锁文件。
        other_sections: Rust 和 Web 直接依赖变更，仅用于发布说明。

    Returns:
        仅包含变更项的 Markdown 正文。
    """
    old_versions = _lock_versions(old_lock)
    new_versions = _lock_versions(new_lock)

    def groups(pyproject: dict[str, Any]) -> dict[str, dict[str, str]]:
        """同时读取新旧配置中的 extra，保留新增和撤销可选能力的记录."""
        project = pyproject.get("project", {})
        optional = project.get("optional-dependencies", {})
        return {
            "Runtime dependencies": _dependency_map(project.get("dependencies", [])),
            **{f"Optional dependencies ({name})": _dependency_map(deps) for name, deps in optional.items()},
            "Build dependencies": _dependency_map(pyproject.get("build-system", {}).get("requires", [])),
            "Development dependencies": _dependency_map(pyproject.get("dependency-groups", {}).get("dev", [])),
        }

    old_groups = groups(old_pyproject)
    new_groups = groups(new_pyproject)
    sections: list[str] = ["## 依赖更新", ""]
    direct_dependencies: set[str] = set()
    for heading in new_groups | old_groups:
        old_deps = old_groups.get(heading, {})
        new_deps = new_groups.get(heading, {})
        direct_dependencies.update(old_deps)
        direct_dependencies.update(new_deps)
        lines = _dependency_lines(old_deps, new_deps, old_versions, new_versions)
        if lines:
            sections.extend([f"### {heading}", *lines, ""])

    project_name = _normalize_name(str(new_pyproject.get("project", {}).get("name", "")))

    lock_only_lines: list[str] = []
    for name in sorted(set(old_versions) | set(new_versions)):
        if name in direct_dependencies or name == project_name:
            continue
        old_version = old_versions.get(name)
        new_version = new_versions.get(name)
        if old_version != new_version and old_version is not None and new_version is not None:
            lock_only_lines.append(f"- `{name}`: `{old_version}` -> `{new_version}`")

    if lock_only_lines:
        sections.extend(["### Lockfile-only dependency updates", *lock_only_lines, ""])

    for heading, lines in (other_sections or {}).items():
        if lines:
            sections.extend([f"### {heading}", *lines, ""])

    if sections == ["## 依赖更新", ""]:
        sections.append("No dependency changes detected.")

    return "\n".join(sections).rstrip() + "\n"


def _read_ref_file(ref: str, path: str) -> str:
    if ref == WORKTREE_REF:
        return Path(path).read_text(encoding="utf-8")
    return subprocess.check_output(
        ["git", "show", f"{ref}:{path}"],
        encoding="utf-8",
        text=True,
    )


def _load_toml(ref: str, path: str) -> dict[str, Any]:
    return tomllib.loads(_read_ref_file(ref, path))


def _direct_versions(ref: str) -> dict[str, dict[str, str]]:
    """从锁文件取各宿主直接依赖的实选版本，允许 2.x 标签没有对应文件."""
    paths = ("Cargo.lock", "web/package-lock.json")
    if ref == WORKTREE_REF:
        present = {path for path in paths if Path(path).is_file()}
    else:
        tracked = subprocess.check_output(["git", "ls-tree", "--name-only", ref, "--", *paths], text=True)
        present = set(tracked.splitlines())

    rust: dict[str, set[str]] = {}
    if "Cargo.lock" in present:
        packages = _load_toml(ref, "Cargo.lock")["package"]
        # 同名 crate 出现多个版本时，Cargo 会在依赖项中附带版本号。
        workspace = [pkg for pkg in packages if "source" not in pkg]
        direct = {tuple(dep.split()[:2]) for pkg in workspace for dep in pkg.get("dependencies", [])}
        for pkg in packages:
            name, version = pkg["name"], pkg["version"]
            if "source" in pkg and ((name,) in direct or (name, version) in direct):
                rust.setdefault(name, set()).add(version)

    web = {}
    if "web/package-lock.json" in present:
        modules = json.loads(_read_ref_file(ref, "web/package-lock.json"))["packages"]
        for group in ("dependencies", "devDependencies", "optionalDependencies"):
            for name in modules[""].get(group, {}):
                web[name] = modules[f"node_modules/{name}"]["version"]
    return {
        "Rust direct dependencies": {name: ", ".join(sorted(versions)) for name, versions in rust.items()},
        "Web direct dependencies": web,
    }


def generate_release_notes(old_ref: str, new_ref: str) -> str:
    """生成两个 Git 引用间的依赖发布说明.

    Args:
        old_ref: 上次发布的标签。
        new_ref: 待发布的提交或 WORKTREE。

    Returns:
        包含 Python 依赖及 Rust、Web 直接依赖变化的 Markdown。
    """
    before = _direct_versions(old_ref)
    after = _direct_versions(new_ref)
    changes = {}
    for heading, old in before.items():
        new = after[heading]
        changes[heading] = [
            f"- `{name}`: `{old.get(name, '—')}` -> `{new.get(name, '—')}`"
            for name in sorted(old.keys() | new.keys())
            if old.get(name) != new.get(name)
        ]
    return build_release_notes(
        _load_toml(old_ref, "pyproject.toml"),
        _load_toml(old_ref, "uv.lock"),
        _load_toml(new_ref, "pyproject.toml"),
        _load_toml(new_ref, "uv.lock"),
        other_sections=changes,
    )


def main(argv: Iterable[str] | None = None) -> int:
    """Run the dependency release notes command."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--old-ref", required=True)
    parser.add_argument("--new-ref", default=WORKTREE_REF)
    parser.add_argument("--output", default="-")
    args = parser.parse_args(list(argv) if argv is not None else None)

    notes = generate_release_notes(args.old_ref, args.new_ref)
    if args.output == "-":
        print(notes, end="")
    else:
        Path(args.output).write_text(notes, encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
