"""从两份固定清单中的真实 WAD 回填 BIN 声音路径."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from league_tools import WAD, WADBuilder
from rman_sample import build_manifest
from wad.path_providers import ManifestBinPathProvider
from wad.report import WADHeaderDiffReport, diff_wad_headers
from wad.resolve import resolve_wad_diff_paths

from riotmanifest.errors import ManifestError
from riotmanifest.manifest import Manifest

WAD_PATH = "DATA/FINAL/Champions/Aatrox.zh_CN.wad.client"
ROOT_WAD = "DATA/FINAL/Champions/Aatrox.wad.client"
SKIN = "data/characters/aatrox/skins/skin0.bin"
FOCUS = "ASSETS/Sounds/Focus.bnk"


@dataclass
class _FakeBankUnit:
    bank_path: list[str]


@dataclass
class _FakeBinNode:
    bank_units: list[_FakeBankUnit]


class _FakeBIN:
    """最小 BIN 解析桩，模拟 `data.bank_units.bank_path` 结构."""

    def __init__(self, data: bytes):
        assert data == b"BIN_BYTES"
        self.data = [
            _FakeBinNode(
                bank_units=[
                    _FakeBankUnit(
                        bank_path=[
                            "ASSETS/Sounds/Focus.bnk",
                            "ASSETS/Sounds/Unmatched.bnk",
                        ]
                    )
                ]
            )
        ]


def _manifest(version: int, unique: str) -> Manifest:
    builder = WADBuilder().add(FOCUS, b"focus" * version, compression="raw")
    language = builder.add(unique, b"sample", compression="raw").to_bytes()
    root = WADBuilder().add(SKIN, b"BIN_BYTES").to_bytes()
    raw, bundles = build_manifest(
        {WAD_PATH: [language], ROOT_WAD: [root]},
        manifest_id=version,
        flags={WAD_PATH: ["zh_CN"], ROOT_WAD: ["en_US"]},
    )
    return Manifest(raw, range_source=lambda b, o, n: bundles[b][o : o + n])


@pytest.fixture
def sources(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Manifest, Manifest, WADHeaderDiffReport]]:
    monkeypatch.setattr("wad.resolve.BIN", _FakeBIN)
    with _manifest(1, "old.bnk") as old, _manifest(2, "new.bnk") as new:
        yield old, new, diff_wad_headers(old, new, target_wad_files=[WAD_PATH], include_unchanged=True)


def test_resolve_wad_diff_paths_backfills_section_path_from_bin(sources) -> None:
    old, new, report = sources
    resolved = resolve_wad_diff_paths(
        report, old_manifest=old, new_manifest=new, path_provider=ManifestBinPathProvider(max_skin_id=0)
    )
    assert isinstance(resolved, WADHeaderDiffReport)
    assert resolved.summary == report.summary
    assert not resolved.files[0].failures
    before = {entry.path_hash: entry for entry in report.files[0].section_diffs}
    after = {entry.path_hash: entry for entry in resolved.files[0].section_diffs}
    assert before[WAD.get_hash(FOCUS)].path is None
    assert after[WAD.get_hash(FOCUS)].path == FOCUS
    assert after[WAD.get_hash("old.bnk")].path is None
    assert after[WAD.get_hash("new.bnk")].path is None
    entry = resolved.manifest_dict()["changed"][0]
    assert entry["path"] == WAD_PATH
    assert "section_diffs" not in resolved.manifest_report.to_dict()["changed"][0]
    sections = {section["path_hash"]: section for section in entry["section_diffs"]}
    assert sections[WAD.get_hash(FOCUS)]["path"] == FOCUS


def test_resolve_wad_diff_paths_requires_explicit_manifests(sources) -> None:
    _, _, report = sources
    with pytest.raises(TypeError, match="old_manifest"):
        resolve_wad_diff_paths(report, path_provider=ManifestBinPathProvider())


def test_report_rejects_cross_version_inputs_before_any_reads(sources) -> None:
    _, _, report = sources
    with _manifest(1, "old.bnk") as old, _manifest(3, "wrong.bnk") as other:
        with pytest.raises(ManifestError, match="version_mismatch") as raised:
            report.check_sources(old, other)
        assert (raised.value.expected, raised.value.actual) == (2, 3)
        with pytest.raises(ManifestError, match="version_mismatch"):
            resolve_wad_diff_paths(report, path_provider=ManifestBinPathProvider(), old_manifest=old, new_manifest=other)
        assert old.stats.requests == other.stats.requests == 0
        assert not old.closed and not other.closed


@pytest.mark.parametrize("cleanup", [True, False])
def test_resolve_wad_diff_paths_download_root_wad_mode_uses_local_wad(
    sources, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cleanup: bool
) -> None:
    old, new, report = sources
    downloaded = []
    download = Manifest.download

    async def record_download(self, files, output_dir, **kwargs):
        downloaded.append((self.manifest_id, tuple(f.name for f in files)))
        return await download(self, files, output_dir, **kwargs)

    def unexpected_range_read(*args, **kwargs):
        pytest.fail("已经下载到本地的根包不应再从远端读取")

    monkeypatch.setattr(Manifest, "download", record_download)
    monkeypatch.setattr("wad.resolve.open_wad", unexpected_range_read)
    cache_root = tmp_path / "cache"
    resolved = resolve_wad_diff_paths(
        report,
        old_manifest=old,
        new_manifest=new,
        path_provider=ManifestBinPathProvider(max_skin_id=0),
        bin_data_source_mode="download_root_wad",
        root_wad_download_dir=cache_root,
        cleanup_downloaded_root_wads=cleanup,
    )
    entries = {entry.path_hash: entry for entry in resolved.files[0].section_diffs}
    assert entries[WAD.get_hash(FOCUS)].path == FOCUS
    assert downloaded == [(1, (ROOT_WAD,)), (2, (ROOT_WAD,))]
    assert len(list(cache_root.rglob("*.wad.client"))) == (0 if cleanup else 2)


@pytest.mark.parametrize("ambiguous", [True, False])
def test_root_failures_do_not_discard_other_version(sources, tmp_path, ambiguous):
    _, new, report = sources
    files = {ROOT_WAD: [WADBuilder().add(SKIN, b"BIN_BYTES").to_bytes()]}
    if ambiguous:
        files[ROOT_WAD.lower()] = [b"other"]
    raw, _ = build_manifest(files, manifest_id=report.old_manifest_id)

    requests = []

    def unavailable(*args):
        requests.append(args)
        raise TimeoutError

    with Manifest(raw, range_source=unavailable, max_retries=0) as old:
        resolved = resolve_wad_diff_paths(
            report,
            old_manifest=old,
            new_manifest=new,
            path_provider=ManifestBinPathProvider(max_skin_id=0),
            bin_data_source_mode="download_root_wad",
            root_wad_download_dir=tmp_path,
        )
        assert len(requests) == (0 if ambiguous else 1)
    (failure,) = resolved.files[0].failures
    assert failure.context["manifest_id"] == report.old_manifest_id
    assert failure.code == ("ambiguous_wad" if ambiguous else "timeout")
    assert failure.retryable == (not ambiguous)
    assert any(section.path == FOCUS for section in resolved.files[0].section_diffs)


def test_manifest_bin_path_provider_builds_bin_seed_paths_and_cache():
    champion_wad = "DATA/FINAL/Champions/Aatrox.zh_CN.wad.client"
    map_wad = "DATA/FINAL/Maps/Shipping/Map11/Map11.wad.client"
    map_levels_wad = "DATA/FINAL/Maps/Shipping/Map11/Map11LEVELS.wad.client"

    provider = ManifestBinPathProvider(
        wad_bin_paths={
            "*": ("data/shared/global.bin",),
            champion_wad: ("data/custom/override.bin",),
        },
        max_skin_id=3,
    )

    champion_paths_first = provider.collect_paths(champion_wad)
    champion_paths_second = provider.collect_paths(champion_wad)
    map_paths = provider.collect_paths(map_wad)
    map_levels_paths = provider.collect_paths(map_levels_wad)
    provider.close()

    assert champion_paths_first == champion_paths_second
    assert "data/characters/aatrox/skins/skin0.bin" in champion_paths_first
    assert "data/characters/aatrox/skins/skin3.bin" in champion_paths_first
    assert "data/characters/aatrox/skins/root.bin" in champion_paths_first
    assert "data/characters/aatrox/aatrox.bin" in champion_paths_first
    assert "data/custom/override.bin" in champion_paths_first
    assert "data/shared/global.bin" in champion_paths_first

    assert "data/maps/shipping/common/common.bin" in map_paths
    assert "data/maps/shipping/map11/map11.bin" in map_paths
    assert "data/shared/global.bin" in map_paths

    assert "data/maps/shipping/map11/map11.bin" in map_levels_paths
    assert "data/maps/shipping/map11/map11levels.bin" in map_levels_paths
