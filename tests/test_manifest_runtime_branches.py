"""从实际路径、原始数据和受控网络边界核对查询及失败语义."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from rman_sample import build_manifest

from riotmanifest import Manifest, ManifestError
from riotmanifest.utils.http_client import HttpClientError


def test_retry_reuses_verified_content_and_preserves_request_id(caplog: pytest.LogCaptureFixture) -> None:
    raw, bundles = build_manifest({"retry.bin": [b"DATA"]})
    calls = []

    def read(bundle: int, offset: int, length: int) -> bytes:
        calls.append((bundle, offset, length))
        if len(calls) == 1:
            raise TimeoutError("private.invalid/?key=secret")
        return bundles[bundle][offset : offset + length]

    with (
        caplog.at_level(logging.DEBUG, logger="riotmanifest.reader"),
        Manifest(raw, range_source=read, max_retries=1) as m,
        m.open("retry.bin") as source,
    ):
        assert source.read_at(0, 4) == source.read_at(0, 4) == b"DATA"
        assert calls == [(1, 0, len(bundles[1]))] * 2
        assert (m.stats.retries, m.stats.cache_hits, m.stats.decoded_bytes) == (1, 1, 4)
    attempts = [r for r in caplog.records if getattr(r, "event", "") == "request_started"]
    assert [r.attempt for r in attempts] == [1, 2]
    assert attempts[0].request_id == attempts[1].request_id
    assert all("secret" not in str(vars(record)) for record in caplog.records)


def test_bad_zstd_is_not_a_valid_read() -> None:
    raw, _ = build_manifest({"decompress.bin": [b"data"]})
    with Manifest(raw, range_source=lambda i, o, n: bytes(n), max_retries=0) as manifest:
        with manifest.open("decompress.bin") as source, pytest.raises(ManifestError) as failure:
            source.read()
        assert (failure.value.code, failure.value.stage) == ("decompression_failed", "decompress")
        assert manifest.stats.requests == 1
        assert not manifest.stats.cache_bytes


def test_wrong_identity_rejected_before_decompression() -> None:
    raw, _ = build_manifest({"a.bin": [b"value"]}, manifest_id=0x8000000000000001)
    with pytest.raises(ManifestError) as error:
        Manifest(raw[:28] + bytes(len(raw) - 28), expected_id=7)
    assert (error.value.stage, error.value.code) == ("open", "version_mismatch")
    assert (error.value.expected, error.value.actual, error.value.manifest_id) == (7, 2**63 + 1, 2**63 + 1)


def test_native_events_share_the_open_operation(caplog: pytest.LogCaptureFixture) -> None:
    raw, _ = build_manifest({"a.bin": [b"value"]}, manifest_id=123)
    with caplog.at_level(logging.DEBUG, logger="riotmanifest.index"), Manifest(raw, expected_id=123) as manifest:
        assert manifest.manifest_id == 123
    records = [r for r in caplog.records if r.name == "riotmanifest.index"]
    assert len({r.operation_id for r in records}) == 1
    assert all(r.elapsed_seconds >= 0 and r.manifest_id == 123 for r in records)
    stages = [(r.stage, r.input_bytes) for r in records if r.event == "native_stage_completed"]
    assert stages == [("header", 28), ("decompress", len(raw) - 28), ("index", int.from_bytes(raw[24:28], "little"))]
    assert records[-1].event == "index_ready"


def test_manifest_sources(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    raw, _ = build_manifest({"path.bin": [b"content"]}, manifest_id=0xFFFFFFFFFFFFFFF1)
    path = tmp_path / "local.manifest"
    path.write_bytes(raw)
    url = "https://example.invalid/sample.manifest"
    monkeypatch.setattr("riotmanifest.manifest.http_get_bytes", {url: raw}.__getitem__)
    for source in (str(path), path, raw, url):
        with Manifest(source) as manifest:
            assert manifest.manifest_id == 0xFFFFFFFFFFFFFFF1
            assert manifest.files["path.bin"].size == 7
            assert manifest.stats.requests == 0


def test_open_errors_are_redacted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    def fail(url: str) -> bytes:
        raise HttpClientError(url)

    monkeypatch.setattr("riotmanifest.manifest.http_get_bytes", fail)
    for source in ("", tmp_path / "secret.manifest", "https://example.invalid/manifest?key=secret"):
        with pytest.raises(ManifestError) as failure:
            Manifest(source)
        assert failure.value.code in {"io", "source_error"}
        assert "secret" not in str(failure.value)
        assert "secret" not in str(failure.value.context)
        assert failure.value.operation_id
    assert all("secret" not in str(vars(record)) for record in caplog.records)


def test_filter_files_with_pattern_and_flags() -> None:
    raw, _ = build_manifest(
        {"DATA/a.bin": [b"A"], "DATA/b.wad.client": [b"B"], "Assets/c.bin": [b"C"]},
        flags={"DATA/a.bin": ["zh_CN"], "DATA/b.wad.client": ["en_US"]},
    )
    with Manifest(raw) as manifest:
        file_a, file_b, file_c = manifest.files.values()
        assert list(manifest.filter_files()) == [file_a, file_b, file_c]
        assert list(manifest.filter_files(pattern=r"\.bin$")) == [file_a, file_c]
        assert list(manifest.filter_files(flag="zh_CN")) == [file_a]
        assert list(manifest.filter_files(pattern="data", flag=["en_US"])) == [file_b]
