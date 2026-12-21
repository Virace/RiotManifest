"""文件动作以实际清单内容、安装所有权和本地身份联合判定."""

from pathlib import Path

import pytest
from rman_sample import build_manifest

from riotmanifest import Manifest, ManifestError
from riotmanifest.update import FileAction, SyncMode
from riotmanifest.update.planner import build_update_plan
from riotmanifest.update.state import FileStamp, InstalledFile, InstalledState, ManifestArchive


def _manifest(content: dict[str, bytes], *, links: dict[str, str] | None = None) -> Manifest:
    """把已知文件与链接交给统一原生入口，避免手造 2.x 文件对象."""
    data = {name: [body] if body else [] for name, body in content.items()}
    raw, _ = build_manifest(data, links=links)
    return Manifest(raw)


def _install(root: Path, manifest: Manifest, content: dict[str, bytes]) -> InstalledState:
    """只将指定文件写入受管集合，以区分同一旧清单下已安装与未安装的路径."""
    archive = ManifestArchive(root)
    records = {}
    for name, data in content.items():
        target = root / name
        target.write_bytes(data)
        records[name] = InstalledFile.capture(manifest.files[name], FileStamp.read(target))
    archive.save(manifest.manifest_id, records)
    state = archive.load_installed()
    assert state is not None
    return state


def test_five_status_mapping(tmp_path: Path) -> None:
    installed = {"keep.bin": b"keep", "patch.bin": b"old!", "moved-old.bin": b"move", "gone.bin": b"gone"}
    updated = {"keep.bin": b"keep", "patch.bin": b"diff", "new.bin": b"new!", "moved-new.bin": b"move"}
    with _manifest(installed) as old, _manifest(updated) as new:
        state = _install(tmp_path, old, installed)
        plan = build_update_plan(
            new, list(updated), tmp_path, mode=SyncMode.AUTO, state=state, old_manifest=old
        )

    assert plan.actions == {
        "keep.bin": FileAction.SKIP,
        "patch.bin": FileAction.PATCH,
        "new.bin": FileAction.NEW,
        "moved-new.bin": FileAction.MOVE,
        "gone.bin": FileAction.REMOVE,
    }
    assert plan.by_action(FileAction.PATCH) == ["patch.bin"]
    assert plan.by_action(FileAction.SKIP) == ["keep.bin"]
    move = next(entry for entry in plan.entries if entry.action is FileAction.MOVE)
    assert move.source == tmp_path / "moved-old.bin"


def test_without_state_falls_back_to_patch_and_skips_links(tmp_path: Path) -> None:
    files = {"a.bin": b"file", "b.link": b""}
    with _manifest(files, links={"b.link": "a.bin"}) as manifest:
        plan = build_update_plan(manifest, list(files), tmp_path, mode=SyncMode.AUTO, state=None)
    assert plan.actions == {"a.bin": FileAction.PATCH, "b.link": FileAction.SKIP}
    assert not plan.by_action(FileAction.REMOVE)


def test_files_subset_restricts_plan(tmp_path: Path) -> None:
    installed = {"only.bin": b"old1", "other.bin": b"old2", "gone.bin": b"gone"}
    with _manifest(installed) as old, _manifest({"only.bin": b"new1", "other.bin": b"new2"}) as new:
        state = _install(tmp_path, old, installed)
        plan = build_update_plan(new, ["only.bin"], tmp_path, mode=SyncMode.AUTO, state=state)
    assert plan.actions == {"only.bin": FileAction.PATCH, "gone.bin": FileAction.REMOVE}


def test_path_missing_from_coverage_defaults_to_patch(tmp_path: Path) -> None:
    with _manifest({"known.bin": b"keep", "unknown.bin": b"same"}) as manifest:
        state = _install(tmp_path, manifest, {"known.bin": b"keep"})
        plan = build_update_plan(manifest, ["unknown.bin"], tmp_path, mode=SyncMode.AUTO, state=state)
    assert plan.actions == {"unknown.bin": FileAction.PATCH}


def test_link_file_is_skip_even_when_changed(tmp_path: Path) -> None:
    with _manifest({"a.link": b"file"}) as old, _manifest({"a.link": b""}, links={"a.link": "b"}) as new:
        state = _install(tmp_path, old, {"a.link": b"file"})
        plan = build_update_plan(new, ["a.link"], tmp_path, mode=SyncMode.AUTO, state=state)
    assert plan.actions == {"a.link": FileAction.SKIP}
    assert not plan.carried


def test_managed_actions_require_membership_and_disk_gate(tmp_path: Path) -> None:
    installed = {"keep.bin": b"keep", "gone.bin": b"gone"}
    all_old = {**installed, "unmanaged.bin": b"user", "moved-old.bin": b"move"}
    updated = {"keep.bin": b"keep", "moved-new.bin": b"move"}
    with _manifest(all_old) as old, _manifest(updated) as new:
        state = _install(tmp_path, old, installed)
        (tmp_path / "keep.bin").write_bytes(b"bad")
        (tmp_path / "moved-old.bin").write_bytes(b"move")
        plan = build_update_plan(
            new, list(updated), tmp_path, mode=SyncMode.AUTO, state=state, old_manifest=old
        )

    assert plan.actions == {
        "keep.bin": FileAction.PATCH,
        "moved-new.bin": FileAction.PATCH,
        "gone.bin": FileAction.REMOVE,
    }
    assert "unmanaged.bin" not in plan.obsolete


def test_symlink_cannot_authorize_skip_or_move(tmp_path: Path) -> None:
    installed = {"keep.bin": b"keep", "moved-old.bin": b"move"}
    with _manifest(installed) as old, _manifest({"keep.bin": b"keep", "moved-new.bin": b"move"}) as new:
        state = _install(tmp_path, old, installed)
        for name in installed:
            source = tmp_path / name
            real = source.rename(source.with_suffix(".original"))
            try:
                source.symlink_to(real)
            except OSError as exc:
                pytest.skip(f"当前环境不允许创建符号链接: {exc}")

        with pytest.raises(ManifestError, match="unsafe_path"):
            build_update_plan(new, ["keep.bin"], tmp_path, mode=SyncMode.AUTO, state=state)
        plan = build_update_plan(new, ["moved-new.bin"], tmp_path, mode=SyncMode.AUTO, state=state)
    assert plan.actions == {"moved-new.bin": FileAction.PATCH}
    assert not plan.obsolete
