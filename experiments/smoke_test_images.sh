#!/usr/bin/env bash
# smoke_test_images.sh -- minimal test that an image built from a committed
# Dockerfile compiles and runs a harness: the harness is compiled inside the
# given image from the committed source, then every operation of every scheme
# of the pilot (N=8192, category 1) runs with a few repetitions, and every
# cell is checked with scripts/validate_cell.py (the validator of the real
# sessions: row count, values, correctness checks). Not a measurement: no
# pinning, no governor, results are discarded after validation.
#
# Usage (from experiments/):  bash smoke_test_images.sh helib   IMAGE
#                             bash smoke_test_images.sh lattigo IMAGE
# e.g. bash smoke_test_images.sh helib helib-env-rebuild
# Output: results/raw/_smoke_<lib>/ (binary, cells, checks, summary.txt).
set -euo pipefail
cd "$(dirname "$0")"
EXP="$(pwd)"
LIB="$1"; IMG="$2"
REPS=3; WARMUP=1; ROWS=$((REPS + WARMUP))
OUT="results/raw/_smoke_$LIB"
rm -rf "$OUT"; mkdir -p "$OUT/checks"
U=(-u "$(id -u):$(id -g)")

echo "== compile ($LIB in $IMG, with $LIB/docker_build.sh)"
[ "$LIB" = helib ] || [ "$LIB" = lattigo ] || { echo "LIB must be helib or lattigo"; exit 1; }
IMAGE="$IMG" BIN="../$OUT/bench" bash "$LIB/docker_build.sh"
if [ "$LIB" = lattigo ]; then
    SCHEMES=(BFV BGV CKKS); OPS=(keygen encrypt decrypt add multiply relinearize rotate)
    PARAMS=/work/lattigo/probe/lattigo_params.csv; WD=/work/lattigo
else
    SCHEMES=(CKKS BGV); OPS=(keygen encrypt decrypt decrypt_full add_inplace multiply relinearize rotate)
    PARAMS=/work/helib/probe/helib_params.csv; WD=/work/$OUT   # HElib writes helib.log to its working directory
fi

ok=0; n=0
for s in "${SCHEMES[@]}"; do for op in "${OPS[@]}"; do
    tag="${LIB}_${s}_${op}"; n=$((n + 1))
    docker run --rm "${U[@]}" -v "$EXP":/work -w "$WD" "$IMG" /work/$OUT/bench \
        --scheme="$s" --N=8192 --category=1 --operation="$op" --reps=$REPS --warmup=$WARMUP --inner-loop=1 \
        --out="/work/$OUT/$tag.csv" --check-out="/work/$OUT/checks/${tag}_check.csv" --params="$PARAMS" \
        > "$OUT/$tag.stdout" 2>&1 || true
    if v=$(python3 scripts/validate_cell.py "$OUT/$tag.csv" --rows $ROWS --warmup $WARMUP \
            --check "$OUT/checks/${tag}_check.csv" 2>&1); then
        ok=$((ok + 1)); echo "  valid    $tag"
    else
        echo "  INVALID  $tag: $v"
    fi
done; done
{
    echo "smoke test: $LIB, image $IMG ($(docker image inspect -f '{{.Id}}' "$IMG"))"
    echo "date: $(date -Iseconds); code commit: $(git rev-parse --short HEAD)"
    echo "cells valid: $ok of $n (reps $REPS, warm-up $WARMUP, inner loop 1)"
} | tee "$OUT/summary.txt"
[ "$ok" = "$n" ]
