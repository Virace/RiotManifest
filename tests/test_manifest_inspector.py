"""`LeagueManifestInspector` 的定向测试."""

from __future__ import annotations

import asyncio
import plistlib
from pathlib import Path

import pytest
from rman_sample import build_manifest

from riotmanifest import File, ManifestError
from riotmanifest.game import (
    ConsistentGameManifestNotFoundError,
    LeagueManifestInspector,
    ManifestInspectionError,
    VersionDisplayMode,
    VersionInfo,
    VersionMatchMode,
)
from riotmanifest.game.factory import ManifestRef
from riotmanifest.manifest import Manifest


def _set_manifest_registry(monkeypatch: pytest.MonkeyPatch, mapping: dict[str, dict[str, bytes]]) -> None:
    """替换固定清单的获取位置，保留实际解析、区间读取与校验."""

    def open_manifest(source: str, *, expected_id: int | None) -> Manifest:
        raw, bundles = build_manifest(
            {name: [value] for name, value in mapping[source].items()}, manifest_id=0x1234
        )
        return Manifest(
            raw,
            expected_id=expected_id,
            range_source=lambda bundle_id, offset, length: bundles[bundle_id][offset : offset + length],
        )

    monkeypatch.setattr("riotmanifest.game.inspection.Manifest", open_manifest)


def _make_version(
    *,
    normalized_build: str,
    patch_version: str,
    metadata_version: str | None = None,
    exe_version: str | None = None,
) -> VersionInfo:
    return VersionInfo(
        normalized_build=normalized_build,
        patch_version=patch_version,
        metadata_version=metadata_version,
        exe_version=exe_version,
    )


def _make_manifest_ref(
    *,
    artifact_group: str,
    url: str,
    version: VersionInfo | None,
) -> ManifestRef:
    return ManifestRef(
        artifact_group=artifact_group,
        region="inspection",
        source="manifest_inspector",
        url=url,
        manifest_id=Path(url).name.removesuffix(".manifest"),
        version=version,
    )


def test_inspect_manifest_prefers_content_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_manifest_registry(
        monkeypatch,
        {
            "https://example.invalid/game.manifest": {
                "content-metadata.json": b'{"version": "16.5.7511533+branch.releases-16-5.content.release"}',
                "League of Legends.exe": b"invalid executable",
            }
        },
    )
    manifest = LeagueManifestInspector().inspect_manifest("https://example.invalid/game.manifest")

    assert manifest.manifest_id == "0000000000001234"
    assert manifest.artifact_group == "game"
    assert manifest.version is not None
    assert manifest.version.normalized_build == "16.5.7511533"
    assert manifest.version.patch_version == "16.5"


@pytest.mark.parametrize(
    ("name", "payload", "group"),
    [
        ("content-metadata.json", b'{"version":"16.5.7511533+branch"}', "game"),
        ("League of Legends.exe", "FileVersion\x0016.5.751.1533".encode("utf-16le"), "game"),
        ("LeagueClient.exe", "ProductVersion\x0016.5.751.1533".encode("utf-16le"), "lcu"),
        ("Contents/LoL/LeagueClient.app/Contents/Info.plist", plistlib.dumps({"CFBundleVersion": "16.5.751.1533"}), "lcu"),
    ],
)
def test_inspect_open_keeps_source_cache_and_borrowed_window(name: str, payload: bytes, group: str) -> None:
    pieces = [b"MZ", bytes((1 << 20) - len(payload)) + payload] if name.endswith(".exe") else [payload]
    raw, bundles = build_manifest({name: pieces, "other": [b"ok"]}, chunks_per_bundle=1, manifest_id=17)
    calls = []
    inspector = LeagueManifestInspector()

    def fetch(bundle, offset, length):
        calls.append(bundle)
        return bundles[bundle][offset : offset + length]

    with Manifest(raw, range_source=fetch, bundle_urls=[]) as m, m.open(name) as source:
        first = inspector.inspect_open(m)
        assert (first.manifest_id, first.artifact_group) == ("0000000000000011", group)
        assert first.version is not None and first.version.normalized_build == "16.5.7511533"
        assert calls == [len(pieces)]
        windows = []

        def read_at(file: File, offset: int, length: int) -> bytes:
            assert file.manifest is m and file.name == name
            windows.append((offset, length))
            with source.window(offset, length) as window:
                return window.read()

        assert inspector.inspect_open(m, read_at=read_at) == first
        assert windows == ([(2, 1 << 20)] if name.endswith(".exe") else [(0, len(payload))])
        assert calls == [len(pieces)]
        assert source.tell() == 0
        with m.open("other") as other:
            assert other.read() == b"ok"
    with pytest.raises(ManifestError, match="read/closed"):
        inspector.inspect_open(m)


def test_inspect_open_preserves_callback_failure_and_cancellation() -> None:
    raw, _ = build_manifest({"content-metadata.json": [b"bad"]})
    inspector = LeagueManifestInspector()

    def cancel(*args) -> bytes:
        raise asyncio.CancelledError

    with Manifest(raw, range_source=lambda *_: pytest.fail("自定义读取失败不应另行回源")) as m:
        with pytest.raises(asyncio.CancelledError):
            inspector.inspect_open(m, read_at=cancel)
        with pytest.raises(ManifestError, match="read/short_read"):
            inspector.inspect_open(m, read_at=lambda *_: b"")
        with pytest.raises(ManifestInspectionError, match="无法解析"):
            inspector.inspect_open(m, read_at=lambda *_: b"bad")
        assert not m.closed and m.stats.requests == 0


def test_inspect_manifest_game_falls_back_to_exe(monkeypatch: pytest.MonkeyPatch) -> None:
    # 版本标签在距末尾 1 MiB 的窗口边界处断开。
    marker = "FileVersion\x00\x0016.5.751.1533".encode("utf-16le")
    payload = b"MZ" + marker + b"\x00" * ((1 << 20) - len(marker) + 4)
    _set_manifest_registry(
        monkeypatch,
        {"https://example.invalid/game.manifest": {"League of Legends.exe": payload}},
    )

    manifest = LeagueManifestInspector().inspect_manifest("https://example.invalid/game.manifest")

    assert manifest.artifact_group == "game"
    assert manifest.version is not None
    assert manifest.version.normalized_build == "16.5.7511533"
    assert manifest.version.dotted_version == "16.5.751.1533"


def test_inspect_manifest_detects_lcu(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_manifest_registry(
        monkeypatch,
        {
            "https://example.invalid/lcu.manifest": {
                "LeagueClient.exe": "ProductVersion\x0016.5.751.8496".encode("utf-16le")
            }
        },
    )
    manifest = LeagueManifestInspector().inspect_manifest("https://example.invalid/lcu.manifest")

    assert manifest.artifact_group == "lcu"
    assert manifest.version is not None
    assert manifest.version.normalized_build == "16.5.7518496"
    assert manifest.version.patch_version == "16.5"


def test_inspect_manifest_returns_unknown_for_non_lol_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_manifest_registry(monkeypatch, {"/tmp/other.manifest": {"foo.txt": b"other"}})

    manifest = LeagueManifestInspector().inspect_manifest("/tmp/other.manifest")

    assert manifest.artifact_group == "unknown"
    assert manifest.version is None


def test_reopen_rejects_replaced_manifest_at_custom_path(tmp_path: Path) -> None:
    path = tmp_path / "current.manifest"
    original, _ = build_manifest({"data.bin": [b"data"]}, manifest_id=1)
    path.write_bytes(original)
    ref = LeagueManifestInspector().inspect_manifest(path)

    replacement, _ = build_manifest({"data.bin": [b"data"]}, manifest_id=2)
    path.write_bytes(replacement)
    with pytest.raises(ManifestError) as mismatch:
        ref.open()
    assert (mismatch.value.stage, mismatch.value.code) == ("open", "version_mismatch")
    assert (mismatch.value.expected, mismatch.value.actual) == (1, 2)


def test_inspect_pair_matches_ignore_revision(monkeypatch: pytest.MonkeyPatch) -> None:
    inspector = LeagueManifestInspector()
    monkeypatch.setattr(
        inspector,
        "inspect_manifest",
        lambda source: {
            "game": _make_manifest_ref(
                artifact_group="game",
                url="https://example.invalid/game.manifest",
                version=_make_version(
                    normalized_build="16.5.7511533",
                    patch_version="16.5",
                    metadata_version="16.5.7511533",
                ),
            ),
            "lcu": _make_manifest_ref(
                artifact_group="lcu",
                url="https://example.invalid/lcu.manifest",
                version=_make_version(
                    normalized_build="16.5.7518496",
                    patch_version="16.5",
                    exe_version="16.5.751.8496",
                ),
            ),
        }[source],
    )

    pair = inspector.inspect_pair(
        "game",
        "lcu",
        match_mode=VersionMatchMode.IGNORE_REVISION,
    )

    assert pair.match_reason == "ignore_revision_fallback"
    assert pair.is_exact_match is False
    assert pair.candidate_count == 1
    assert str(pair.version) == "16.5"


def test_inspect_pair_supports_patch_latest_for_newer_game(monkeypatch: pytest.MonkeyPatch) -> None:
    inspector = LeagueManifestInspector()
    monkeypatch.setattr(
        inspector,
        "inspect_manifest",
        lambda source: {
            "game": _make_manifest_ref(
                artifact_group="game",
                url="https://example.invalid/game.manifest",
                version=_make_version(
                    normalized_build="16.5.7519084",
                    patch_version="16.5",
                    metadata_version="16.5.7519084",
                ),
            ),
            "lcu": _make_manifest_ref(
                artifact_group="lcu",
                url="https://example.invalid/lcu.manifest",
                version=_make_version(
                    normalized_build="16.5.7518496",
                    patch_version="16.5",
                    exe_version="16.5.751.8496",
                ),
            ),
        }[source],
    )

    pair = inspector.inspect_pair(
        "lcu",
        "game",
        match_mode=VersionMatchMode.PATCH_LATEST,
        version_display_mode=VersionDisplayMode.GAME,
    )

    assert pair.match_reason == "patch_latest_fallback"
    assert pair.version.value == "16.5.7519084"


def test_inspect_pair_strict_raises_without_exact_match(monkeypatch: pytest.MonkeyPatch) -> None:
    inspector = LeagueManifestInspector()
    monkeypatch.setattr(
        inspector,
        "inspect_manifest",
        lambda source: {
            "game": _make_manifest_ref(
                artifact_group="game",
                url="https://example.invalid/game.manifest",
                version=_make_version(
                    normalized_build="16.5.7511533",
                    patch_version="16.5",
                    metadata_version="16.5.7511533",
                ),
            ),
            "lcu": _make_manifest_ref(
                artifact_group="lcu",
                url="https://example.invalid/lcu.manifest",
                version=_make_version(
                    normalized_build="16.5.7518496",
                    patch_version="16.5",
                    exe_version="16.5.751.8496",
                ),
            ),
        }[source],
    )

    with pytest.raises(ConsistentGameManifestNotFoundError, match="严格匹配"):
        inspector.inspect_pair("lcu", "game", match_mode=VersionMatchMode.STRICT)


def test_inspect_pair_rejects_non_pair_inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    inspector = LeagueManifestInspector()
    monkeypatch.setattr(
        inspector,
        "inspect_manifest",
        lambda source: _make_manifest_ref(
            artifact_group="game",
            url=f"https://example.invalid/{source}.manifest",
            version=_make_version(
                normalized_build="16.5.7511533",
                patch_version="16.5",
                metadata_version="16.5.7511533",
            ),
        ),
    )

    with pytest.raises(ManifestInspectionError, match="无法组成一对"):
        inspector.inspect_pair("a", "b")


def test_inspect_manifests_dispatches_by_count(monkeypatch: pytest.MonkeyPatch) -> None:
    inspector = LeagueManifestInspector()
    single_result = _make_manifest_ref(
        artifact_group="unknown",
        url="/tmp/one.manifest",
        version=None,
    )
    pair_result = object()
    monkeypatch.setattr(inspector, "inspect_manifest", lambda source: single_result)
    monkeypatch.setattr(inspector, "inspect_pair", lambda *args, **kwargs: pair_result)

    assert inspector.inspect_manifests("one") is single_result
    assert inspector.inspect_manifests("one", "two") is pair_result
    with pytest.raises(ValueError, match="只支持 1 个或 2 个"):
        inspector.inspect_manifests("one", "two", "three")


def test_inspect_pair_rejects_patch_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    inspector = LeagueManifestInspector()
    monkeypatch.setattr(
        inspector,
        "inspect_manifest",
        lambda source: {
            "game": _make_manifest_ref(
                artifact_group="game",
                url="https://example.invalid/game.manifest",
                version=_make_version(
                    normalized_build="16.6.7511533",
                    patch_version="16.6",
                    metadata_version="16.6.7511533",
                ),
            ),
            "lcu": _make_manifest_ref(
                artifact_group="lcu",
                url="https://example.invalid/lcu.manifest",
                version=_make_version(
                    normalized_build="16.5.7518496",
                    patch_version="16.5",
                    exe_version="16.5.751.8496",
                ),
            ),
        }[source],
    )

    with pytest.raises(ConsistentGameManifestNotFoundError, match="补丁版本不一致"):
        inspector.inspect_pair("lcu", "game")


def test_inspect_pair_rejects_newer_game_in_ignore_revision(monkeypatch: pytest.MonkeyPatch) -> None:
    inspector = LeagueManifestInspector()
    monkeypatch.setattr(
        inspector,
        "inspect_manifest",
        lambda source: {
            "game": _make_manifest_ref(
                artifact_group="game",
                url="https://example.invalid/game.manifest",
                version=_make_version(
                    normalized_build="16.5.7519084",
                    patch_version="16.5",
                    metadata_version="16.5.7519084",
                ),
            ),
            "lcu": _make_manifest_ref(
                artifact_group="lcu",
                url="https://example.invalid/lcu.manifest",
                version=_make_version(
                    normalized_build="16.5.7518496",
                    patch_version="16.5",
                    exe_version="16.5.751.8496",
                ),
            ),
        }[source],
    )

    with pytest.raises(ConsistentGameManifestNotFoundError, match="高于"):
        inspector.inspect_pair("lcu", "game")


def test_detect_artifact_group_rejects_ambiguous_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    import riotmanifest.game.inspection as game_inspection

    _set_manifest_registry(
        monkeypatch,
        {
            "https://example.invalid/ambiguous.manifest": {
                game_inspection.GAME_CONTENT_METADATA_PATH: b"{}",
                game_inspection.LCU_EXE_PATH: b"PE",
            }
        },
    )
    with pytest.raises(ManifestInspectionError, match="同时命中 LCU/GAME 特征"):
        LeagueManifestInspector().inspect_manifest("https://example.invalid/ambiguous.manifest")


def test_resolve_lcu_version_supports_macos_plist(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_manifest_registry(
        monkeypatch,
        {
            "https://example.invalid/mac.manifest": {
                "Contents/LoL/LeagueClient.app/Contents/Info.plist": plistlib.dumps(
                    {"FileVersion": "16.5.751.8496"}
                )
            }
        },
    )
    ref = LeagueManifestInspector().inspect_manifest("https://example.invalid/mac.manifest")
    assert ref.artifact_group == "lcu"
    assert ref.version is not None
    assert ref.version.normalized_build == "16.5.7518496"
    assert ref.version.exe_version == "16.5.751.8496"


def test_manifest_inspection_helpers_validate_payloads() -> None:
    import riotmanifest.game.inspection as game_inspection

    raw, _ = build_manifest({"other": [b"unrelated"]})
    with Manifest(raw) as manifest, pytest.raises(ManifestInspectionError, match="不存在目标文件"):
        LeagueManifestInspector()._resolve_game_version(manifest)
    with pytest.raises(ManifestInspectionError, match="无法解析 content-metadata.json"):
        game_inspection._extract_game_version_from_metadata(b"{")
    with pytest.raises(ManifestInspectionError, match="缺少有效的 version 字段"):
        game_inspection._extract_game_version_from_metadata(b'{"version": ""}')
    with pytest.raises(ManifestInspectionError, match="未携带可用版本信息"):
        game_inspection._require_manifest_version(
            _make_manifest_ref(
                artifact_group="unknown",
                url="https://example.invalid/unknown.manifest",
                version=None,
            )
        )
