#!/usr/bin/env bash
set -euo pipefail
shopt -s nullglob
[[ "$(uname -m)" == arm64 && "$(git rev-parse HEAD)" == "$WORKFLOW_SHA" ]]
[[ "$RELEASE_SHA" =~ ^[0-9a-f]{40}$ ]]
root="$PWD"
export PATH="$HOME/.cargo/bin:$PATH"
export UV_PYTHON_PREFERENCE=only-managed
if ! command -v uv >/dev/null || [[ "$(uv --version)" != "uv 0.14.0 "* ]]; then
  # GitHub 与备用机都可以从没有 Python 的环境启动。
  curl -fsSL --retry 2 -o uv.tar.gz \
    https://github.com/astral-sh/uv/releases/download/0.14.0/uv-aarch64-apple-darwin.tar.gz
  echo "9f29a3f22aff771cb5695eb5e3f77e359177e6d09ea0278b0aa3928ec6b63fb1  uv.tar.gz" | shasum -a 256 -c -
  tar -xzf uv.tar.gz uv-aarch64-apple-darwin/uv
  export PATH="$root/uv-aarch64-apple-darwin:$PATH"
fi
# 手动补发时，发布标签可能早于当前编排提交。
if [[ "$WORKFLOW_SHA" != "$RELEASE_SHA" ]]; then
  git fetch --no-tags --depth=1 https://github.com/Virace/RiotManifest.git "$RELEASE_SHA"
  git worktree add --detach release-src "$RELEASE_SHA"
  cd release-src
fi
[[ "$(git rev-parse HEAD)" == "$RELEASE_SHA" ]]
if ! command -v cargo >/dev/null; then
  curl -fsSL --retry 2 -o rustup-init \
    https://static.rust-lang.org/rustup/archive/1.29.4/aarch64-apple-darwin/rustup-init
  echo "217d1f3386b158fa54c14e234bf59b060abfb955d511e2603e94ace0467796f8  rustup-init" | shasum -a 256 -c -
  chmod +x rustup-init
  ./rustup-init -y --profile minimal --no-modify-path --default-toolchain 1.99.1
fi
rustc -vV
cargo --version


uv run --no-project --python 3.12 --with maturin==1.17.0 \
  maturin build --release --locked --out dist
wheels=(dist/riotmanifest-"$RELEASE_VERSION"-cp311-abi3-macosx_*_arm64.whl)
[[ ${#wheels[@]} == 1 ]]
uv run --no-project --isolated --python 3.12 --with "./${wheels[0]}" \
  python -I .github/scripts/check_wheel.py "$RELEASE_VERSION"

# 两种构建机交回完全相同的归档结构，统一由 GitHub 核对。
cd dist
files=(*.whl)
[[ ${#files[@]} == 1 ]]
git rev-parse HEAD > source-commit.txt
shasum -a 256 "${files[@]}" > SHA256SUMS
zip -q -0 "$root/macos-arm-release.zip" "${files[@]}" source-commit.txt SHA256SUMS
