#!/usr/bin/env bash
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
OUT="${1:-$PWD/cuda_bw}"
command -v nvcc >/dev/null || { echo "nvcc not found; install NVIDIA CUDA toolkit or use an existing nvcc" >&2; exit 1; }
nvcc -O2 -arch=sm_61 -o "$OUT" "$ROOT/scripts/cuda_bw.cu"
echo "Built $OUT"
