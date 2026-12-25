#!/usr/bin/env bash
# Smoke-test cuda_bw on every visible P102-100, selected by PCI BDF (NOT ordinal).
# Usage: sudo bash examples/test_cuda_bw.sh [MiB] [iters]
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
BIN="${CUDA_BW:-$ROOT/cuda_bw}"
[[ -x "$BIN" ]] || { echo "Build first: bash examples/build_cuda_bw.sh (or set CUDA_BW)"; exit 1; }
MIB="${1:-64}"; ITERS="${2:-3}"
OUT="${CUDA_BW_LOG_DIR:-$PWD/cuda_bw_logs}"; mkdir -p "$OUT"
rc=0
for b in $(lspci -Dn | awk '$3=="10de:1b07"{print $1}'); do
  safe="${b//:/_}"; log="$OUT/cuda_${safe}.log"
  echo "=== $b -> $log ==="
  # First argument is a legacy hint and is ignored when the BDF is present.
  if "$BIN" 0 "$MIB" "$ITERS" "$b" 0 | tee "$log"; then
    grep -q "device=NVIDIA P102-100.*pci=$b" "$log" || { echo "ERROR: wrong CUDA device selected for $b" >&2; rc=1; }
    grep -q 'data=PASS' "$log" || rc=1
  else rc=1; fi
done
exit $rc
