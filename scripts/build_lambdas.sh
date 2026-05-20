#!/usr/bin/env bash
# Build all FSx ONTAP catalog Lambda functions. Produces per-Lambda directories
# in cdk/.build/<name>/ that CDK can consume via Code.from_asset().
set -euo pipefail

HERE="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
REPO_ROOT="$( cd "$HERE/.." && pwd )"
OUT_ROOT="$REPO_ROOT/cdk/.build"

build_one() {
    local name="$1"
    local src="$REPO_ROOT/lambda/$name"
    local out="$OUT_ROOT/$name"
    echo "[build] $name → $out"
    rm -rf "$out"
    mkdir -p "$out"
    cp "$src/handler.py" "$out/"
    if [ -f "$src/requirements.txt" ]; then
        pip3 install \
            --target "$out" \
            --platform manylinux2014_x86_64 \
            --implementation cp --python-version 3.12 \
            --only-binary=:all: --upgrade \
            -r "$src/requirements.txt" >/dev/null
    fi
    find "$out" -type d -name "__pycache__" -prune -exec rm -rf {} +
    find "$out" -type d -name "tests" -prune -exec rm -rf {} +
    find "$out" -type d -name "*.dist-info" -prune -exec rm -rf {} +
    rm -rf "$out/pip" "$out/setuptools" "$out/wheel" 2>/dev/null || true
    du -sh "$out"
}

build_one worker
build_one committer
build_one coordinator
build_one snapshot
build_one athena_setup

echo "[build] done"
