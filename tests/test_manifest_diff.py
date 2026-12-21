"""Manifest 文件差异分析能力测试."""

from __future__ import annotations

import json

import pytest
from rman_sample import build_manifest

from riotmanifest.diff import diff_manifests
from riotmanifest.manifest import Manifest


def _manifest(
    identity: int, entries: dict[str, bytes], flags: dict[str, list[str]] | None = None, *, algorithm: int = 4
) -> Manifest:
    """用各路径的独立明文构建同大小、不同内容或迁移路径的清单对."""
    raw, _ = build_manifest(
        {name: [data] for name, data in entries.items()}, manifest_id=identity, flags=flags, hash_type=algorithm
    )
    return Manifest(raw)


def test_diff_manifests_detects_changed_added_removed_and_move():

    old_manifest = _manifest(
        1,
        {"DATA/keep.bin": b"a", "DATA/change.bin": b"b", "DATA/remove.bin": b"c", "DATA/moved/old_path.bin": b"d"},
    )
    new_manifest = _manifest(
        2, {"DATA/keep.bin": b"a", "DATA/change.bin": b"e", "DATA/add.bin": b"f", "DATA/moved/new_path.bin": b"d"}
    )

    report = diff_manifests(old_manifest, new_manifest, include_unchanged=True)

    assert {item.path for item in report.added} == {"DATA/add.bin", "DATA/moved/new_path.bin"}
    assert {item.path for item in report.removed} == {"DATA/remove.bin", "DATA/moved/old_path.bin"}
    assert {item.path for item in report.changed} == {"DATA/change.bin"}
    assert {item.path for item in report.unchanged} == {"DATA/keep.bin"}

    assert report.moved == (
        type(report.moved[0])(
            old_path="DATA/moved/old_path.bin",
            new_path="DATA/moved/new_path.bin",
            size=1,
            chunk_digest=report.moved[0].chunk_digest,
        ),
    )


def test_diff_manifests_supports_flags_and_targets():

    old_manifest = _manifest(
        1,
        {"DATA/common.bin": b"a", "DATA/lang.zh.bin": b"b", "DATA/lang.en.bin": b"d"},
        flags={"DATA/lang.zh.bin": ["zh_CN"], "DATA/lang.en.bin": ["en_US"]},
    )
    new_manifest = _manifest(
        2,
        {"DATA/common.bin": b"a", "DATA/lang.zh.bin": b"c", "DATA/lang.en.bin": b"d"},
        flags={"DATA/lang.zh.bin": ["zh_CN"], "DATA/lang.en.bin": ["en_US"]},
    )

    assert diff_manifests(old_manifest, new_manifest, target_files=[], flags="zh_CN").summary.total_old == 0
    assert diff_manifests(old_manifest, new_manifest, flags=[]).summary.total_new == 0
    single = diff_manifests(old_manifest, new_manifest, target_files="DATA/common.bin")
    assert [item.path for item in single.unchanged] == ["DATA/common.bin"]

    zh_report = diff_manifests(old_manifest, new_manifest, flags="zh_CN")
    assert {item.path for item in zh_report.changed} == {"DATA/lang.zh.bin"}
    assert not zh_report.added
    assert not zh_report.removed

    target_report = diff_manifests(
        old_manifest,
        new_manifest,
        target_files=["DATA/common.bin", "DATA/missing.bin"],
    )
    assert {item.path for item in target_report.unchanged} == {"DATA/common.bin"}
    assert any("missing.bin" in warning for warning in target_report.summary.warnings)


def test_diff_manifests_target_files_override_pattern_and_flags():

    old_manifest = _manifest(1, {"DATA/FINAL/Champions/Renata.zh_CN.wad.client": b"a"})
    new_manifest = _manifest(2, {"DATA/FINAL/Champions/Renata.zh_CN.wad.client": b"a"})

    report = diff_manifests(
        old_manifest,
        new_manifest,
        target_files=["DATA/FINAL/Champions/Renata.zh_CN.wad.client"],
        # 故意给错误过滤条件，验证 target_files 优先级。
        flags="en_US",
        pattern=r"^NOT_MATCH$",
        include_unchanged=True,
        filter_source="old",
    )
    assert report.summary.total_common == 1
    assert report.summary.changed_count == 0
    assert report.summary.unchanged_count == 1
    assert any("filter_source 将被忽略" in warning for warning in report.summary.warnings)


def test_diff_manifests_warns_for_low_overlap():

    old_manifest = _manifest(1, {"A/one.bin": b"a", "A/two.bin": b"b"})
    new_manifest = _manifest(2, {"B/one.bin": b"c", "B/two.bin": b"d"})

    report = diff_manifests(old_manifest, new_manifest)
    assert any("没有任何公共路径" in warning for warning in report.summary.warnings)


def test_diff_manifests_supports_filter_source_old():

    old_manifest = _manifest(1, {"DATA/lang_only.bin": b"a"}, flags={"DATA/lang_only.bin": ["zh_CN"]})
    new_manifest = _manifest(2, {"DATA/lang_only.bin": b"b"})

    report_both = diff_manifests(old_manifest, new_manifest, flags="zh_CN", filter_source="both")
    assert report_both.summary.removed_count == 1
    assert report_both.summary.changed_count == 0

    report_old = diff_manifests(old_manifest, new_manifest, flags="zh_CN", filter_source="old")
    assert report_old.summary.removed_count == 0
    assert report_old.summary.changed_count == 1
    assert report_old.changed[0].path == "DATA/lang_only.bin"


def test_diff_manifests_supports_filter_source_new_with_unflagged_files():

    old_manifest = _manifest(1, {"DATA/lang.zh.bin": b"a", "DATA/plain.bin": b"c"}, flags={"DATA/lang.zh.bin": ["zh_CN"]})
    new_manifest = _manifest(
        2,
        {"DATA/lang.zh.bin": b"b", "DATA/plain.bin": b"c", "DATA/new.zh.bin": b"d"},
        flags={"DATA/lang.zh.bin": ["zh_CN"], "DATA/new.zh.bin": ["zh_CN"]},
    )

    report = diff_manifests(
        old_manifest,
        new_manifest,
        flags=["zh_CN"],
        include_unflagged_when_flags=True,
        include_unchanged=True,
        filter_source="new",
    )
    assert {item.path for item in report.changed} == {"DATA/lang.zh.bin"}
    assert {item.path for item in report.added} == {"DATA/new.zh.bin"}
    assert {item.path for item in report.unchanged} == {"DATA/plain.bin"}


def test_diff_manifests_validates_arguments():
    old_manifest = _manifest(1, {})
    new_manifest = _manifest(2, {})

    with pytest.raises(TypeError, match="manifest 参数必须"):
        diff_manifests(123, new_manifest)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="filter_source"):
        diff_manifests(old_manifest, new_manifest, filter_source="invalid")  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="hash_type_mismatch_mode"):
        diff_manifests(old_manifest, new_manifest, hash_type_mismatch_mode="invalid")  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="overlap_warning_threshold"):
        diff_manifests(old_manifest, new_manifest, overlap_warning_threshold=1.5)


def test_diff_manifests_accepts_manifest_file_path(tmp_path):
    old_file = tmp_path / "old.manifest"
    new_file = tmp_path / "new.manifest"
    old_file.write_bytes(build_manifest({"DATA/sample.bin": [b"old"]})[0])
    new_file.write_bytes(build_manifest({"DATA/sample.bin": [b"new"]})[0])

    report = diff_manifests(str(old_file), new_file)
    assert report.summary.changed_count == 1
    assert report.changed[0].path == "DATA/sample.bin"


def test_diff_releases_owned_inputs_and_keeps_borrowed_manifest_open(monkeypatch):
    raw, _ = build_manifest({"DATA/file": [b"new"]})
    with _manifest(1, {"DATA/file": b"old"}) as old:
        closed = []
        close = Manifest.close

        def track_close(manifest):
            closed.append(manifest)
            close(manifest)

        monkeypatch.setattr(Manifest, "close", track_close)
        report = diff_manifests(old, raw)
        assert len(closed) == 1 and closed[0].closed
        assert not old.closed
        with pytest.raises(TypeError):
            diff_manifests(raw, object())
        assert len(closed) == 2 and closed[1].closed
        monkeypatch.undo()
    assert report.changed[0].path == "DATA/file"
    assert "section_diffs" not in report.to_dict()["changed"][0]


def test_diff_manifests_handles_hash_type_mismatch_modes():

    old_manifest = _manifest(1, {"DATA/mismatch.bin": b"1234567890"}, algorithm=3)
    new_manifest = _manifest(2, {"DATA/mismatch.bin": b"1234567890"}, algorithm=4)

    loose_report = diff_manifests(old_manifest, new_manifest, hash_type_mismatch_mode="loose", include_unchanged=True)
    assert loose_report.summary.changed_count == 0
    assert loose_report.summary.unchanged_count == 0
    assert loose_report.summary.unverified_count == 1
    assert loose_report.unverified[0].chunk_compare_skip_reason == "hash_type_mismatch"
    assert diff_manifests(old_manifest, new_manifest).unverified[0].path == "DATA/mismatch.bin"
    assert any("hash_type_mismatch_mode='strict'" in warning for warning in loose_report.summary.warnings)

    strict_report = diff_manifests(old_manifest, new_manifest, hash_type_mismatch_mode="strict")
    assert strict_report.summary.changed_count == 1
    assert "chunk_hash_types" in strict_report.changed[0].changed_fields


def test_manifest_diff_report_json_helpers(tmp_path):

    old_manifest = _manifest(1, {"DATA/sample.bin": b"a"})
    new_manifest = _manifest(2, {"DATA/sample.bin": b"a"})

    report = diff_manifests(old_manifest, new_manifest, include_unchanged=True)
    payload = report.to_dict()
    assert payload["summary"]["unchanged_count"] == 1

    compact_payload = report.to_dict(collapse_equal_pairs=True)
    compact_entry = compact_payload["unchanged"][0]
    assert "old_size" not in compact_entry
    assert "new_size" not in compact_entry
    assert compact_entry["size"] == 1
    assert compact_entry["flags"] is None
    assert compact_entry["link"] == ""
    assert "chunk_digest" in compact_entry

    text = report.to_pretty_json()
    parsed = json.loads(text)
    assert parsed["summary"]["unchanged_count"] == 1

    compact_text = report.to_pretty_json(collapse_equal_pairs=True)
    compact_parsed = json.loads(compact_text)
    assert "old_size" not in compact_parsed["unchanged"][0]
    assert "size" in compact_parsed["unchanged"][0]

    out_file = tmp_path / "diff.json"
    saved = report.dump_pretty_json(out_file, collapse_equal_pairs=True)
    assert saved == str(out_file)
    assert out_file.is_file()
    saved_payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert "old_flags" not in saved_payload["unchanged"][0]
    assert "flags" in saved_payload["unchanged"][0]
