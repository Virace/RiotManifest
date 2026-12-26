#!/usr/bin/env bash
set -euo pipefail

# 构建和试装都用受管解释器，Linux 只在 manylinux2014 环境内编译。
export UV_PYTHON_PREFERENCE=only-managed
[[ "$(git rev-parse HEAD)" == "$SOURCE_SHA" ]]
scripts="$(cd "$(dirname "$0")" && pwd)"
build=(uv run --isolated --no-project --python 3.12 --with maturin==1.17.0
       maturin build --release --locked --out dist --interpreter python)
versions=(3.12)
case "$1" in
  manylinux2014_*)
    [[ "$1" == "manylinux2014_$(uname -m)" ]]
    # 复用宿主的原生 Rust 工具链和 uv。镜像为对应架构提供编译器与 glibc 基线。
    docker run --rm -v "$PWD:/io" -w /io \
      -v "$(rustc --print sysroot):/opt/rust:ro" -v "$(command -v uv):/opt/tools/uv:ro" \
      -e UV_PYTHON_PREFERENCE "quay.io/pypa/$1:latest" \
      bash -c 'export PATH="/opt/rust/bin:/opt/tools:$PATH"; exec "$@"' bash \
      "${build[@]}" --compatibility manylinux2014
    platform="$1.*"
    ;;
  win_amd64)
    "${build[@]}"
    platform="$1"
    versions=(3.11 3.12 3.13 3.14 3.15)
    ;;
  macosx_x86_64|macosx_arm64)
    "${build[@]}"
    platform="macosx_*_${1#macosx_}"
    ;;
  *) exit 1 ;;
esac
uv run --no-project --python 3.12 python -I "$scripts/check_dist.py" \
  "$RELEASE_VERSION" "$platform" --python "${versions[@]}"
