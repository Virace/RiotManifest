"""用与原生层无关的 Python 实现检验分片内容和跨算法边界."""

from __future__ import annotations

import pytest
from rman_sample import build_manifest, reference_id

from riotmanifest import Manifest, ManifestError
from riotmanifest.manifest import restore


@pytest.mark.parametrize("algorithm", [1, 2, 3, 4])
def test_compute_chunk_hash_algorithms(algorithm: int) -> None:
    data = b"manifest-hash-test"
    raw, bundles = build_manifest({"file": [data]}, hash_type=algorithm)
    with Manifest(raw) as manifest:
        file = manifest.files["file"]
        chunk = file.chunks[0]
        assert chunk.id == reference_id(data, algorithm)
        assert restore(chunk, file.hash_type, bundles[1]) == data

        # 校验顺序同时覆盖预期 ID 和异常中的实际 ID，避免把校验失败当成空读。
        damaged = chunk._replace(id=chunk.id ^ 1)
        with pytest.raises(ManifestError) as failure:
            restore(damaged, file.hash_type, bundles[1])
        error = failure.value
        assert (error.code, error.stage, error.expected, error.actual) == (
            "hash_mismatch",
            "verify",
            damaged.id,
            reference_id(data, algorithm),
        )
