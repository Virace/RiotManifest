"""以明确的字段语义、长度和错误码检查公开原生解析入口."""

from __future__ import annotations

import struct

import pytest
from rman_sample import build_manifest, reference_id, zstd

from riotmanifest import Manifest, ManifestError


@pytest.mark.parametrize(
    ("start", "replacement", "code"),
    [
        (0, b"XXXX", "invalid_magic"),
        (4, b"\x01\x00", "unsupported_version"),
        (6, b"\x00\x00", "unsupported_flags"),
        (8, struct.pack("<I", 27), "invalid_offset"),
    ],
)
def test_invalid_header(start: int, replacement: bytes, code: str) -> None:
    raw, _ = build_manifest({"a": [b"value"]})
    corrupt = raw[:start] + replacement + raw[start + len(replacement) :]
    with pytest.raises(ManifestError) as failure:
        Manifest(corrupt)
    assert (failure.value.stage, failure.value.code) == ("header", code)


def test_truncation_and_invalid_offsets_have_structured_failures() -> None:
    raw, _ = build_manifest({"a": [b"value"]})
    for data, expected, actual in [(b"RMAN", 28, 4), (raw[:-1], len(raw) - 28, len(raw) - 29)]:
        with pytest.raises(ManifestError) as failure:
            Manifest(data)
        error = failure.value
        assert (error.code, error.stage, error.expected, error.actual) == ("truncated", "header", expected, actual)

    body = zstd.decompress(raw[28:])
    bad = zstd.compress(b"\xff" * 4 + body[4:])
    with pytest.raises(ManifestError) as failure:
        Manifest(raw[:12] + struct.pack("<I", len(bad)) + raw[16:28] + bad)
    assert (failure.value.code, failure.value.stage) == ("invalid_offset", "parse")


def test_body_size_includes_all_frames() -> None:
    # 真实 GAME 71598DE0893FA296 由多帧和可跳过帧组成，首帧长度小于声明的正文长度。
    raw, _ = build_manifest({"sample.bin": [b"data"]}, manifest_id=0x1234)
    body = zstd.decompress(raw[28:])
    payload = zstd.compress(body[:12]) + zstd.compress(body[12:]) + struct.pack("<II", 0x184D2A50, 0)
    prefix = raw[:12] + struct.pack("<I", len(payload)) + raw[16:24]
    with Manifest(prefix + raw[24:28] + payload + b"signature") as manifest:
        assert manifest.manifest_id == 0x1234
        assert manifest.files["sample.bin"].size == 4
    for size in [len(body) - 1, len(body) + 1]:
        with pytest.raises(ManifestError) as failure:
            Manifest(prefix + struct.pack("<I", size) + payload)
        error = failure.value
        assert (error.code, error.stage, error.expected, error.actual) == (
            "size_mismatch",
            "decompress",
            size,
            len(body),
        )


def test_default_parameter_and_explicit_index_select_different_hashes() -> None:
    data = b"same content"
    raw, bundles = build_manifest(
        {"a.bin": [data], "dir/b.bin": [data], "copy": []},
        flags={"a.bin": ["en_US", "zh_CN"], "copy": ["ja_JP"]},
        links={"copy": "dir/b.bin"},
        parameters=(3, 4),
        indices={"dir/b.bin": 1},
    )
    with Manifest(raw, range_source=lambda i, o, n: bundles[i][o : o + n]) as manifest:
        a, b, link = manifest.files.values()
        assert (a.parameter, a.hash_type, b.parameter, b.hash_type) == (None, 3, 1, 4)
        assert (a.flags, b.flags, link.link) == (("en_US", "zh_CN"), (), "dir/b.bin")
        assert a.chunks[0].id == reference_id(data, 3)
        assert b.chunks[0].id == reference_id(data, 4)
        assert b.chunks[0].offset == a.chunks[0].compressed_size
        assert b.chunks[0].size == len(data)
        with a.open() as first, b.open() as second:
            assert first.read() == second.read() == data
        assert manifest.stats.requests == 2


@pytest.mark.parametrize(
    ("params", "index", "code"),
    [((), 0, "missing_parameters"), ((4,), 99, "invalid_parameter"), ((7,), 0, "unsupported_hash")],
)
def test_invalid_verification_parameters_never_fetch(params: tuple[int, ...], index: int, code: str) -> None:
    raw, _ = build_manifest({"a.bin": [b"value"]}, parameters=params, indices={"a.bin": index})
    with Manifest(raw, range_source=lambda *_: pytest.fail("不得请求正文")) as manifest:
        with manifest.open("a.bin") as source, pytest.raises(ManifestError) as failure:
            source.read_at(0, 1)
        assert (failure.value.code, failure.value.stage) == (code, "parameters")
        assert manifest.stats.requests == manifest.stats.cache_bytes == 0
