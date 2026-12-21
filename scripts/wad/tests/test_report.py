"""用真实目录验证组合报告，覆盖目标选择、错误隔离和关闭后的导出."""

import json

import pytest
from league_tools import WAD, WADBuilder
from rman_sample import build_manifest
from wad.report import diff_wad_headers

from riotmanifest import Manifest

CHANGED = "DATA/FINAL/Test.wad.client"
STABLE = "DATA/FINAL/Stable.wad.client"
ADDED = "DATA/FINAL/Added.wad.client"
REMOVED = "DATA/FINAL/Removed.wad.client"
BROKEN = "DATA/FINAL/Broken.wad.client"


def _manifest(identity, files):
    raw, bundles = build_manifest({key: [value] for key, value in files.items()}, manifest_id=identity)
    return Manifest(raw, range_source=lambda b, o, n: bundles[b][o : o + n])


@pytest.fixture
def sources():
    stable = WADBuilder().add("stable.bin", b"unchanged").to_bytes()
    old_data = WADBuilder().add("focus.bin", b"A").add("old.bin", b"B").to_bytes()
    new_data = WADBuilder().add("focus.bin", b"C").add("new.bin", b"D").to_bytes()
    with (
        _manifest(1, {CHANGED: old_data, STABLE: stable, REMOVED: stable, BROKEN: b"broken"}) as old,
        _manifest(2, {CHANGED: new_data, STABLE: stable, ADDED: stable, BROKEN: stable}) as new,
    ):
        yield old, new


def test_focused_headers(sources):
    report = diff_wad_headers(
        *sources,
        target_wad_files=[CHANGED, STABLE, ADDED, REMOVED],
        inner_paths={CHANGED: ["focus.bin", "missing.bin"]},
        include_unchanged=True,
    )
    files = {item.wad_path: item for item in report.files}
    assert files[ADDED].status == "added"
    assert files[REMOVED].status == "removed"
    assert files[STABLE].status == "unchanged"
    assert files[CHANGED].status == "changed"
    assert files[CHANGED].missing_focused_paths == ("missing.bin",)
    (section,) = files[CHANGED].section_diffs
    assert section.path_hash == WAD.get_hash("focus.bin")
    assert section.status == "changed"


def test_requires_both_sources_and_explicit_wads(sources):
    with pytest.raises(TypeError, match="new_manifest"):
        diff_wad_headers(sources[0], target_wad_files=[CHANGED])
    with pytest.raises(ValueError, match="target_wad_files"):
        diff_wad_headers(*sources)
    with pytest.raises(ValueError, match=r"\.wad\.client"):
        diff_wad_headers(*sources, target_wad_files=["other.txt"])
    assert all(m.stats.requests == 0 for m in sources)


def test_header_error_is_local_and_stable_wads_are_skipped(sources):
    report = diff_wad_headers(*sources, target_wad_files=[CHANGED, STABLE, BROKEN])
    assert report.summary.error_count == 1
    files = {item.wad_path: item for item in report.files}
    assert STABLE not in files
    assert files[BROKEN].status == "error"
    (failure,) = files[BROKEN].failures
    assert (failure.code, failure.stage) == ("invalid_wad", "wad_header")
    assert failure.context["manifest_id"] == 1
    assert {s.path_hash: s.status for s in files[CHANGED].section_diffs} == {
        WAD.get_hash("focus.bin"): "changed",
        WAD.get_hash("old.bin"): "removed",
        WAD.get_hash("new.bin"): "added",
    }


def test_detached_report_json(sources, tmp_path):
    report = diff_wad_headers(*sources, target_wad_files=[CHANGED], inner_paths=["focus.bin"])
    for manifest in sources:
        manifest.close()
    payload = report.to_dict(collapse_manifest_equal_pairs=True)
    assert payload["old_manifest_id"] == "0000000000000001"
    assert payload["new_manifest_id"] == "0000000000000002"
    assert payload["summary"]["changed_count"] == 1
    entry = payload["manifest_report"]["changed"][0]
    assert entry["section_diffs"][0]["path_hash"] == WAD.get_hash("focus.bin")
    assert "old_size" not in entry and "size" in entry
    assert set(report.to_dict(manifest_report_mode="summary")["manifest_report"]) == {"summary", "moved"}
    assert "manifest_report" not in report.to_dict(manifest_report_mode="none")
    assert json.loads(report.to_pretty_json())["files"][0]["wad_path"] == CHANGED
    path = tmp_path / "report.json"
    assert report.dump_pretty_json(path) == str(path)
    assert json.loads(path.read_text(encoding="utf-8"))["summary"]["changed_count"] == 1
