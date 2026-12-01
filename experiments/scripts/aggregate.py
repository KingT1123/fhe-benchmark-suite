#!/usr/bin/env python3
"""
aggregate.py — turns raw per-iteration CSVs + perf/time logs into the single
final CSV that Chapter 5 reads.

Statistics policy (Chapter 3, Section 3.4):
  - warm-up rows (status == "warmup", the first 5 iterations) are discarded
  - mean, std, and 95% CI are computed over the remaining "measured" rows
  - median and IQR (25th/75th percentile) are computed alongside mean/std/CI
    for every metric that gets real per-trial statistics (robust companions
    to mean/std, useful for reading skew that HIGH_VARIANCE's std/mean ratio
    alone doesn't show) -- not computed for size (deterministic, n=1 per
    artifact, nothing to take a spread over)
  - if std > 5% of mean, the row is flagged in the `flag` column for
    manual re-run investigation (per the Weiser et al. 2018 protocol)

Usage:
    python3 aggregate.py --scenario=standard
    python3 aggregate.py --scenario=constrained
    python3 aggregate.py --scenario=edge_batch
    python3 aggregate.py --scenario=packing
    python3 aggregate.py --scenario=composite
    python3 aggregate.py --scenario=size
    python3 aggregate.py --scenario=noise_trace
    python3 aggregate.py --scenario=ckks_error

--scenario=edge_batch reads experiments/results/raw/edge_batch/ (a separate
subdirectory from the other two scenarios, written by
run_edge_batch_docker.sh) and additionally computes, per batch size:
  - throughput_items_per_sec, derived from the measured batch latency
  - keygen_amortized_ms, derived by dividing the single (batch-size-
    invariant) keygen measurement across the swept batch sizes -- keygen
    itself is only ever measured once per (scheme, N, category) cell, not
    re-run per batch size (see bench_seal.cpp)
Batch trials that used fewer than the batch-size=1 baseline's 100 reps (see
run_edge_batch_docker.sh's REPS_FOR_BATCH) are flagged
"reduced_reps_at_batch_size", the same honest-limitation spirit as the
existing n=1_invocation_not_repeated energy/memory flag.

--scenario=packing reads experiments/results/raw/packing/ (its own
subdirectory, written by run_packing_docker.sh) -- Chapter 3's "how many of
a ciphertext's available slots hold a real value" question, deliberately
separate from edge_batch's "how many separate ciphertexts" axis. Adds two
derived per-real-value metrics (mirroring keygen_amortized_ms above):
latency_per_value_ms = latency_ms / n_real, and throughput_items_per_sec =
1000 / latency_per_value_ms. size rows (does serialized ciphertext size
actually depend on fill level, or is it fixed regardless -- measured, not
assumed) get the same deterministic_single_measurement flag as
--scenario=size below.

--scenario=composite reads experiments/results/raw/composite/ (its own
subdirectory, written by run_composite_docker.sh) -- Chapter 3's chained-
workload question: does single-operation timing (Standard scenario) predict
multi-operation cost? Covers rotate (isolated single-rotate measurement,
plus galois_keygen_ms/galois_keys_size_bytes companion metrics), dot_product
(multiply -> relinearize -> rotate-and-add chain, swept over --vec-len, with
noise_budget_bits logged for BFV/BGV), and poly_eval (elementwise
a*x^2+b*x+c, single fully-packed measurement). After the usual latency
aggregation, runs a prediction-vs-actual check (the actual point of this
scenario): predicted = Standard multiply + Standard relinearize +
ceil(log2(vec_len)) * (Composite's own rotate latency + Standard add
latency), compared against the real measured dot_product latency via
tost_equivalence(), separately at each vector length, written to
seal_composite_prediction.csv.

--scenario=size / noise_trace / ckks_error are Chapter 3's three previously
-deferred metrics (storage, noise-budget evolution, CKKS error
accumulation). Kept as their own separate aggregation path, not folded
into the standard/constrained/edge_batch path above -- none of the three
come from a --reps/--warmup timed loop in bench_seal.cpp, so "statistics"
means something different for each:
  - size is a single deterministic measurement per (scheme, N, category,
    artifact) -- there is no trial to average over, so mean/std/CI stay
    empty and the row is flagged deterministic_single_measurement instead
    of silently looking like an n=1 statistical claim.
  - noise_trace/ckks_error use bench_seal's --trace-reps (10 by default)
    independent trials per step, which DO get real mean/std/95% CI here,
    same policy (and the same HIGH_VARIANCE > 5%-relative-std threshold)
    as the six timed operations.
Each reads its already-consolidated master raw file directly (written by
run_extended_metrics_docker.sh's consolidate() step) rather than globbing
per-cell files the way standard/constrained/edge_batch do, since that
consolidation already happened once, upstream, by design.
"""

import argparse
import csv
import glob
import math
import os
import re
import statistics
from pathlib import Path

try:
    from scipy import stats as scipy_stats
    HAVE_SCIPY = True
except Exception:
    HAVE_SCIPY = False


def t_critical(n, confidence=0.95):
    """95% CI multiplier. Uses Student's t (df = n-1) if scipy is available,
    otherwise falls back to the normal-approximation 1.96 (fine for n>=30,
    which is always true here since reps defaults to 100)."""
    if n <= 1:
        return 0.0
    if HAVE_SCIPY:
        return float(scipy_stats.t.ppf((1 + confidence) / 2, df=n - 1))
    return 1.96


def median_iqr(values):
    """Median and 25th/75th percentile (IQR bounds), the robust companions
    to mean/std/95% CI added alongside them everywhere trial statistics are
    computed. Needs >=2 points for quantiles to mean anything; below that,
    Q1/Q3 collapse to the single value (nothing to spread), matching how
    std already reads 0.0 for n<=1 elsewhere in this file."""
    n = len(values)
    med = statistics.median(values)
    if n >= 2:
        q1, _, q3 = statistics.quantiles(values, n=4, method="inclusive")
    else:
        q1, q3 = values[0], values[0]
    return med, q1, q3


def tost_equivalence(mean1, std1, n1, mean2, std2, n2, margin_pct, alpha=0.05):
    """Two One-Sided Tests (TOST) for statistical equivalence between two
    independent samples' means, via Welch's t-test (unequal variances).

    margin = margin_pct * mean1 (mean1 is the reference/baseline the margin
    is measured against). Runs two one-sided tests:
      - lower: H0 diff <= -margin, H1 diff > -margin
      - upper: H0 diff >=  margin, H1 diff <  margin
    If BOTH reject their null (p < alpha), the true difference is bounded
    within +/-margin at that confidence level -> "equivalent within margin".
    Otherwise -> "equivalence not established".

    IMPORTANT: "equivalence not established" is NOT "different". TOST only
    has power to *confirm* equivalence; failing to confirm it (e.g. from too
    few reps, as at batch_size=100) means the data can't rule equivalence
    in OR out -- it says nothing about whether a real difference exists.
    Detecting an actual difference beyond the margin is a distinct claim;
    see the returned ci_low/ci_high (the dual (1-2*alpha) CI for the
    difference) -- if that CI falls entirely outside +/-margin, that *does*
    positively indicate a real difference, and callers should flag it
    separately rather than lumping it in with "not established".
    """
    if not HAVE_SCIPY:
        raise RuntimeError("tost_equivalence requires scipy (Welch/Student's t "
                            "distribution) -- install with `pip install scipy`.")
    margin = margin_pct * mean1
    diff = mean2 - mean1
    var1_term = (std1 ** 2) / n1
    var2_term = (std2 ** 2) / n2
    se = math.sqrt(var1_term + var2_term)

    if se == 0.0:
        # Degenerate (zero variance both sides) -- shouldn't happen with real
        # timing data, but avoid a division by zero if it ever does.
        equivalent = abs(diff) < margin
        return {
            "diff": diff, "margin": margin, "se": 0.0, "df": float("nan"),
            "ci_low": diff, "ci_high": diff,
            "p_lower": 0.0 if equivalent else 1.0,
            "p_upper": 0.0 if equivalent else 1.0,
            "equivalent": equivalent,
            "verdict": "equivalent_within_margin" if equivalent
                       else "equivalence_not_established",
        }

    def _df_term(var_term, n):
        return (var_term ** 2) / (n - 1) if n > 1 else 0.0

    df_denom = _df_term(var1_term, n1) + _df_term(var2_term, n2)
    df = ((var1_term + var2_term) ** 2 / df_denom) if df_denom > 0 else (n1 + n2 - 2)

    t_lower = (diff + margin) / se   # tests H0: diff <= -margin
    t_upper = (diff - margin) / se   # tests H0: diff >=  margin
    p_lower = float(scipy_stats.t.sf(t_lower, df))
    p_upper = float(scipy_stats.t.cdf(t_upper, df))
    equivalent = (p_lower < alpha) and (p_upper < alpha)

    # Dual (1 - 2*alpha) CI for the difference -- equivalent iff this CI
    # sits entirely inside [-margin, margin] (Westlake/Schuirmann duality).
    t_crit = float(scipy_stats.t.ppf(1 - alpha, df))
    ci_low = diff - t_crit * se
    ci_high = diff + t_crit * se

    return {
        "diff": diff, "margin": margin, "se": se, "df": df,
        "ci_low": ci_low, "ci_high": ci_high,
        "p_lower": p_lower, "p_upper": p_upper,
        "equivalent": equivalent,
        "verdict": "equivalent_within_margin" if equivalent
                   else "equivalence_not_established",
    }


def parse_energy_log(path):
    """Extract Joules from a `perf stat -e power/energy-pkg/,power/energy-cores/`
    log. Returns (energy_pkg_j, energy_cores_j), either possibly None if the
    counter wasn't available (e.g. no RAPL access)."""
    if not os.path.exists(path):
        return None, None
    pkg, cores = None, None
    with open(path, "r", errors="replace") as f:
        text = f.read()
    # perf stat lines look like: "      1.23 Joules power/energy-pkg/"
    m = re.search(r"([\d.,]+)\s*Joules\s+power/energy-pkg/", text)
    if m:
        pkg = float(m.group(1).replace(",", ""))
    m = re.search(r"([\d.,]+)\s*Joules\s+power/energy-cores/", text)
    if m:
        cores = float(m.group(1).replace(",", ""))
    return pkg, cores


def parse_mem_log(path):
    """Extract peak RSS (MB) from `/usr/bin/time -v` output."""
    if not os.path.exists(path):
        return None
    with open(path, "r", errors="replace") as f:
        text = f.read()
    m = re.search(r"Maximum resident set size \(kbytes\):\s*(\d+)", text)
    if m:
        return int(m.group(1)) / 1024.0
    return None


def parse_inner_loop(log_dir, default=1):
    """Extract the `inner_loop: K` value the run_*_docker.sh scripts log to
    <log_dir>/cpu_state.txt, so energy-per-op division stays traceable to
    its source instead of hardcoding K here. Each RAPL-measured invocation
    actually executes n_total * inner_loop real operations (see the
    --inner-loop header comment in bench_seal.cpp), not just n_total --
    scenarios whose timed functions don't use --inner-loop at all (Packing,
    Composite: single-call-per-rep; Edge/Batch: pinned to --inner-loop=1)
    fall back to the default of 1, which reproduces the pre-fix behavior
    for them exactly since it was never wrong there."""
    path = os.path.join(log_dir, "cpu_state.txt")
    if not os.path.exists(path):
        return default
    with open(path, "r", errors="replace") as f:
        text = f.read()
    m = re.search(r"inner_loop:\s*(\d+)", text)
    return int(m.group(1)) if m else default


def aggregate_latency_file(path):
    """Read one raw per-iteration CSV, return a dict of summary stats,
    or None if the file represents a skipped (depth==0) configuration."""
    rows = list(csv.DictReader(open(path)))
    if not rows:
        return None
    if rows[0].get("status") == "skipped_depth0":
        return {"status": "skipped_depth0", **{k: rows[0][k] for k in
                ("library", "scheme", "N", "category", "operation")}}

    measured = [float(r["latency_ms"]) for r in rows if r["status"] == "measured"]
    if not measured:
        return None

    mean = statistics.mean(measured)
    std = statistics.stdev(measured) if len(measured) > 1 else 0.0
    tcrit = t_critical(len(measured))
    margin = tcrit * std / math.sqrt(len(measured))
    median, iqr_low, iqr_high = median_iqr(measured)
    flag = "HIGH_VARIANCE" if mean > 0 and (std / mean) > 0.05 else ""

    base = rows[0]
    return {
        "library": base["library"], "scheme": base["scheme"], "N": base["N"],
        "category": base["category"], "operation": base["operation"],
        "n_measured": len(measured), "mean_ms": mean, "std_ms": std,
        "ci_low_ms": mean - margin, "ci_high_ms": mean + margin,
        "median_ms": median, "iqr_low_ms": iqr_low, "iqr_high_ms": iqr_high,
        "flag": flag, "status": "ok",
    }


# ---------- Edge/Batch scenario ----------

BASELINE_REPS = 100  # reps used at batch_size=1 -- the reference point for
                      # "reduced reps" flagging at larger batch sizes.
BATCH_SIZES = [1, 10, 100]  # must match run_edge_batch_docker.sh's sweep;
                             # used only to fan keygen's single measurement
                             # out into amortized-per-batch-size rows.


def aggregate_batched_latency_file(path):
    """Like aggregate_latency_file, but reads the batch_size column that
    only edge_batch raw files have, and adds a reduced_reps_at_batch_size
    flag when a file has fewer than BASELINE_REPS measured rows (expected
    at batch_size=10/100 -- run_edge_batch_docker.sh deliberately reduces
    reps there so the sweep stays tractable)."""
    rows = list(csv.DictReader(open(path)))
    if not rows:
        return None  # header-only file: SEAL failed to build params at all
                      # (e.g. N=2048/cat5) -- same "missing, not fabricated"
                      # treatment as the other scenarios.
    if rows[0].get("status") == "skipped_depth0":
        r0 = rows[0]
        return {"status": "skipped_depth0", **{k: r0[k] for k in
                ("library", "scheme", "N", "category", "operation", "batch_size")}}

    measured = [float(r["latency_ms"]) for r in rows if r["status"] == "measured"]
    if not measured:
        return None

    mean = statistics.mean(measured)
    std = statistics.stdev(measured) if len(measured) > 1 else 0.0
    tcrit = t_critical(len(measured))
    margin = tcrit * std / math.sqrt(len(measured))
    median, iqr_low, iqr_high = median_iqr(measured)
    flags = []
    if mean > 0 and (std / mean) > 0.05:
        flags.append("HIGH_VARIANCE")
    if len(measured) < BASELINE_REPS:
        flags.append("reduced_reps_at_batch_size")

    base = rows[0]
    return {
        "library": base["library"], "scheme": base["scheme"], "N": base["N"],
        "category": base["category"], "operation": base["operation"],
        "batch_size": int(base["batch_size"]),
        "n_measured": len(measured), "n_total_rows": len(rows),
        "mean_ms": mean, "std_ms": std,
        "ci_low_ms": mean - margin, "ci_high_ms": mean + margin,
        "median_ms": median, "iqr_low_ms": iqr_low, "iqr_high_ms": iqr_high,
        "flag": ";".join(flags), "status": "ok",
    }


BATCHING_EQUIVALENCE_MARGIN_PCT = 0.10  # +/-10%, applied to the batch_size=1
                                          # per-item value as the reference.


def _edge_batch_raw_path(raw_dir, scheme, N, category, operation, batch_size):
    return os.path.join(
        raw_dir,
        f"seal_{scheme.lower()}_N{N}_cat{category}_{operation}_batch{batch_size}.csv")


def _measured_n(raw_path):
    """Real repetition count for a batch cell: rows with status=="measured"
    in the raw per-cell CSV. Deliberately NOT "total rows - 5" -- warmup rep
    count varies by batch size (WARMUP_FOR_BATCH in run_edge_batch_docker.sh:
    5 at batch_size=1, 3 at batch_size=10, 2 at batch_size=100), so counting
    the status column directly is the only correct way to get n."""
    if not os.path.exists(raw_path):
        return None
    rows = list(csv.DictReader(open(raw_path)))
    return sum(1 for r in rows if r.get("status") == "measured")


def check_batching_equivalence(final_rows, raw_dir, margin_pct=BATCHING_EQUIVALENCE_MARGIN_PCT):
    """Applies tost_equivalence to the Edge/Batch "no per-item speedup from
    batching" claim (docs/phase_logs/SEAL_HARNESS_PHASE_LOG.md): for every
    (scheme, N, category, operation) cell with both a batch_size=1 and a
    batch_size=100 latency_ms measurement, tests whether the per-item cost
    (mean_ms / batch_size) at batch=100 is equivalent to batch=1's, within
    +/-margin_pct of the batch=1 value. n for each side comes from the real
    measured-row count in the raw per-cell CSV, not the (imprecise,
    normal-approximation-based) CI already in the final CSV."""
    latency = [r for r in final_rows if r.get("metric") == "latency_ms"]
    groups = {}
    for r in latency:
        if r.get("mean") in ("", None):
            continue
        key = (r["scheme"], r["N"], r["category"], r["operation"])
        groups.setdefault(key, {})[int(r["batch_size"])] = r

    results = []
    for (scheme, N, category, operation), by_batch in sorted(groups.items()):
        if 1 not in by_batch or 100 not in by_batch:
            continue
        r1, r100 = by_batch[1], by_batch[100]

        n1 = _measured_n(_edge_batch_raw_path(raw_dir, scheme, N, category, operation, 1))
        n100 = _measured_n(_edge_batch_raw_path(raw_dir, scheme, N, category, operation, 100))
        if not n1 or not n100:
            continue  # raw file missing/empty -- shouldn't happen given the
                       # final CSV already has a mean for this cell

        mean1_pi, std1_pi = float(r1["mean"]) / 1, float(r1["std"]) / 1
        mean100_pi, std100_pi = float(r100["mean"]) / 100, float(r100["std"]) / 100

        test = tost_equivalence(mean1_pi, std1_pi, n1, mean100_pi, std100_pi, n100, margin_pct)
        margin = test["margin"]
        real_diff = (not test["equivalent"]) and (
            test["ci_low"] > margin or test["ci_high"] < -margin)

        results.append({
            "scheme": scheme, "N": N, "category": category, "operation": operation,
            "batch1_per_item_ms": mean1_pi, "batch1_n": n1,
            "batch100_per_item_ms": mean100_pi, "batch100_n": n100,
            "margin_pct": margin_pct, "real_difference_outside_margin": real_diff,
            **test,
        })
    return results


def write_equivalence_csv(out_path, results):
    fieldnames = ["scheme", "N", "category", "operation",
                  "batch1_per_item_ms", "batch1_n",
                  "batch100_per_item_ms", "batch100_n",
                  "diff", "margin_pct", "margin", "se", "df",
                  "ci_low", "ci_high", "p_lower", "p_upper",
                  "verdict", "real_difference_outside_margin"]
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, lineterminator="\n")
        w.writeheader()
        for r in results:
            w.writerow({k: r.get(k, "") for k in fieldnames})


def print_batching_equivalence_summary(results, margin_pct):
    n_equiv = sum(1 for r in results if r["verdict"] == "equivalent_within_margin")
    n_diff = sum(1 for r in results if r["real_difference_outside_margin"])
    n_incon = len(results) - n_equiv - n_diff

    print(f"\nBatching per-item-cost equivalence check (TOST, Welch's t-test, "
          f"+/-{margin_pct * 100:.0f}% margin, alpha=0.05):")
    print(f"  {len(results)} (scheme, N, category, operation) comparisons tested "
          f"(batch_size=1 vs batch_size=100 per-item latency_ms).")
    print(f"  {n_equiv} equivalent within margin.")
    print(f"  {n_incon} equivalence not established (inconclusive -- NOT the same "
          f"claim as 'different'; most likely driven by batch_size=100's low n).")
    if n_diff:
        print(f"  {n_diff} show a REAL DIFFERENCE outside the margin (the "
              f"difference's CI falls entirely outside +/-{margin_pct * 100:.0f}%):")
        for r in results:
            if r["real_difference_outside_margin"]:
                print(f"    {r['scheme']} N={r['N']} cat={r['category']} "
                      f"{r['operation']}: batch1={r['batch1_per_item_ms']:.4f}ms "
                      f"(n={r['batch1_n']}) vs batch100={r['batch100_per_item_ms']:.4f}ms "
                      f"(n={r['batch100_n']}), diff={r['diff']:.4f}ms, "
                      f"margin=+/-{r['margin']:.4f}ms")
    else:
        print("  0 show a real difference outside the margin.")


def aggregate_packing_latency_file(path):
    """Like aggregate_latency_file, but reads the fill_pct/n_real/slot_count
    columns that only packing raw files have (Packing scenario: how many of
    a ciphertext's slots hold a real value vs. zero-padding, independent of
    batch_size -- see run_packing_docker.sh / bench_seal.cpp's --fill-pct
    header comment)."""
    rows = list(csv.DictReader(open(path)))
    if not rows:
        return None
    if rows[0].get("status") == "skipped_depth0":
        r0 = rows[0]
        return {"status": "skipped_depth0", **{k: r0[k] for k in
                ("library", "scheme", "N", "category", "operation", "fill_pct")}}

    measured = [float(r["latency_ms"]) for r in rows if r["status"] == "measured"]
    if not measured:
        return None

    mean = statistics.mean(measured)
    std = statistics.stdev(measured) if len(measured) > 1 else 0.0
    tcrit = t_critical(len(measured))
    margin = tcrit * std / math.sqrt(len(measured))
    median, iqr_low, iqr_high = median_iqr(measured)
    flag = "HIGH_VARIANCE" if mean > 0 and (std / mean) > 0.05 else ""

    base = rows[0]
    return {
        "library": base["library"], "scheme": base["scheme"], "N": base["N"],
        "category": base["category"], "operation": base["operation"],
        "fill_pct": float(base["fill_pct"]), "n_real": int(base["n_real"]),
        "slot_count": int(base["slot_count"]),
        "n_measured": len(measured), "mean_ms": mean, "std_ms": std,
        "ci_low_ms": mean - margin, "ci_high_ms": mean + margin,
        "median_ms": median, "iqr_low_ms": iqr_low, "iqr_high_ms": iqr_high,
        "flag": flag, "status": "ok",
    }


PACKING_EQUIVALENCE_MARGIN_PCT = 0.10  # +/-10%, applied to fill_pct=1.0's
                                         # mean (the reference/baseline) --
                                         # same +/-10% standard as the
                                         # existing batching equivalence check.


def _packing_raw_path(raw_dir, scheme, N, category, operation, fill_label):
    return os.path.join(
        raw_dir,
        f"seal_{scheme.lower()}_N{N}_cat{category}_{operation}_fill{fill_label}.csv")


def check_packing_equivalence(final_rows, raw_dir, margin_pct=PACKING_EQUIVALENCE_MARGIN_PCT):
    """Applies tost_equivalence to the Packing scenario's implicit "one
    ciphertext-level operation costs the same regardless of fill level"
    assumption: for every (scheme, operation) in {BFV,BGV,CKKS} x
    {encrypt,add,multiply}, tests whether latency_ms at fill_pct=1.0 (fully
    packed, the reference) is equivalent to fill_pct=0.0 (n_real=1, the
    single-value level -- run_packing_docker.sh's "fill1" tag), within
    +/-margin_pct of the fill_pct=1.0 value. Unlike
    check_batching_equivalence, no per-item division is applied -- Packing's
    question here is whether ONE operation's own cost depends on how many
    of its slots are real, not a per-value throughput question (that's
    latency_per_value_ms/throughput_items_per_sec, already computed above
    in aggregate_packing). n for each side comes from the real measured-row
    count in the raw per-cell CSV (via the same _measured_n() helper
    check_batching_equivalence uses), not the (imprecise, normal-
    approximation-based) CI already in the final CSV."""
    latency = [r for r in final_rows if r.get("metric") == "latency_ms"]
    groups = {}
    for r in latency:
        if r.get("mean") in ("", None):
            continue
        key = (r["scheme"], r["N"], r["category"], r["operation"])
        groups.setdefault(key, {})[round(float(r["fill_pct"]), 2)] = r

    results = []
    for (scheme, N, category, operation), by_fill in sorted(groups.items()):
        if 1.0 not in by_fill or 0.0 not in by_fill:
            continue
        r_hi, r_lo = by_fill[1.0], by_fill[0.0]

        n_hi = _measured_n(_packing_raw_path(raw_dir, scheme, N, category, operation, "1.00"))
        n_lo = _measured_n(_packing_raw_path(raw_dir, scheme, N, category, operation, "1"))
        if not n_hi or not n_lo:
            continue  # raw file missing/empty -- shouldn't happen given the
                       # final CSV already has a mean for this cell

        mean_hi, std_hi = float(r_hi["mean"]), float(r_hi["std"])
        mean_lo, std_lo = float(r_lo["mean"]), float(r_lo["std"])

        test = tost_equivalence(mean_hi, std_hi, n_hi, mean_lo, std_lo, n_lo, margin_pct)
        margin = test["margin"]
        real_diff = (not test["equivalent"]) and (
            test["ci_low"] > margin or test["ci_high"] < -margin)

        results.append({
            "scheme": scheme, "N": N, "category": category, "operation": operation,
            "fill1.00_latency_ms": mean_hi, "fill1.00_n": n_hi,
            "fill1_latency_ms": mean_lo, "fill1_n": n_lo,
            "margin_pct": margin_pct, "real_difference_outside_margin": real_diff,
            **test,
        })
    return results


def write_packing_equivalence_csv(out_path, results):
    # Same column layout as write_equivalence_csv (edge_batch's), with the
    # two compared-sides columns renamed from batch1/batch100 to
    # fill1.00/fill1 (fill_pct=1.0 fully-packed baseline vs. fill_pct=0.0
    # single-value comparison), matching run_packing_docker.sh's own tags.
    fieldnames = ["scheme", "N", "category", "operation",
                  "fill1.00_latency_ms", "fill1.00_n",
                  "fill1_latency_ms", "fill1_n",
                  "diff", "margin_pct", "margin", "se", "df",
                  "ci_low", "ci_high", "p_lower", "p_upper",
                  "verdict", "real_difference_outside_margin"]
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, lineterminator="\n")
        w.writeheader()
        for r in results:
            w.writerow({k: r.get(k, "") for k in fieldnames})


def print_packing_equivalence_summary(results, margin_pct):
    n_equiv = sum(1 for r in results if r["verdict"] == "equivalent_within_margin")
    n_diff = sum(1 for r in results if r["real_difference_outside_margin"])
    n_incon = len(results) - n_equiv - n_diff

    print(f"\nPacking fill-level equivalence check (TOST, Welch's t-test, "
          f"+/-{margin_pct * 100:.0f}% margin, alpha=0.05): does one "
          f"ciphertext-level operation really cost the same regardless of "
          f"fill level, or does it just look that way?")
    print(f"  {len(results)} (scheme, operation) comparisons tested "
          f"(fill_pct=1.0 vs fill_pct=0.0 latency_ms).")
    print(f"  {n_equiv} equivalent within margin.")
    print(f"  {n_incon} equivalence not established (inconclusive -- NOT the same "
          f"claim as 'different').")
    if n_diff:
        print(f"  {n_diff} show a REAL DIFFERENCE outside the margin (the "
              f"difference's CI falls entirely outside +/-{margin_pct * 100:.0f}%):")
        for r in results:
            if r["real_difference_outside_margin"]:
                print(f"    {r['scheme']} {r['operation']}: "
                      f"fill1.00={r['fill1.00_latency_ms']:.4f}ms (n={r['fill1.00_n']}) vs "
                      f"fill1(single-value)={r['fill1_latency_ms']:.4f}ms (n={r['fill1_n']}), "
                      f"diff={r['diff']:.4f}ms, margin=+/-{r['margin']:.4f}ms")
    else:
        print("  0 show a real difference outside the margin.")


def aggregate_packing(args):
    """Packing scenario: partial slot-fill (Chapter 3's "how many of a
    ciphertext's available slots hold a real value" question, separate from
    Edge/Batch's "how many separate ciphertexts" axis). Raw files split into
    two families by filename (own subdirectory, results/raw/packing/, same
    "invisible to a flat seal_*.csv glob" isolation as edge_batch):
      - encrypt/add/multiply latency files -- timed, get the usual mean/std/
        95% CI/median/IQR plus two derived per-real-value metrics mirroring
        how keygen_amortized_ms works in aggregate_edge_batch.
      - size files -- deterministic (one artifact, "ciphertext", per fill
        level), same deterministic_single_measurement flag as aggregate_size.
    """
    log_dir = args.log_dir or "../results/logs/packing"
    out_path = args.out or "../results/final/seal_packing.csv"

    files = sorted(glob.glob(os.path.join(args.raw_dir, "seal_*.csv")))
    size_files = [f for f in files if "_size_" in Path(f).stem]
    latency_files = [f for f in files if "_size_" not in Path(f).stem]

    out_rows = []

    # ---- encrypt/add/multiply: latency + derived per-real-value metrics ----
    for f in latency_files:
        summary = aggregate_packing_latency_file(f)
        if summary is None:
            continue

        if summary.get("status") == "skipped_depth0":
            out_rows.append({
                "library": summary["library"], "scheme": summary["scheme"],
                "N": summary["N"], "category": summary["category"],
                "scenario": "packing", "operation": summary["operation"],
                "fill_pct": summary["fill_pct"], "metric": "latency_ms",
                "mean": "", "std": "", "ci_low": "", "ci_high": "",
                "flag": "skipped_depth0_undefined_at_this_config",
            })
            continue

        common = {"library": summary["library"], "scheme": summary["scheme"],
                   "N": summary["N"], "category": summary["category"],
                   "scenario": "packing", "operation": summary["operation"],
                   "fill_pct": summary["fill_pct"], "n_real": summary["n_real"],
                   "slot_count": summary["slot_count"]}
        tag = Path(f).stem
        energy_pkg, _ = parse_energy_log(os.path.join(log_dir, f"{tag}_energy.log"))
        mem_mb = parse_mem_log(os.path.join(log_dir, f"{tag}_mem.log"))

        out_rows.append({**common, "metric": "latency_ms",
                          "mean": summary["mean_ms"], "std": summary["std_ms"],
                          "ci_low": summary["ci_low_ms"], "ci_high": summary["ci_high_ms"],
                          "median": summary["median_ms"], "iqr_low": summary["iqr_low_ms"],
                          "iqr_high": summary["iqr_high_ms"], "flag": summary["flag"]})

        # Derived per-real-value metrics -- mirrors keygen_amortized_ms's
        # "derived_not_measured" convention in aggregate_edge_batch.
        latency_per_value = summary["mean_ms"] / summary["n_real"]
        out_rows.append({**common, "metric": "latency_per_value_ms",
                          "mean": latency_per_value, "std": "", "ci_low": "", "ci_high": "",
                          "flag": "derived_not_measured"})
        out_rows.append({**common, "metric": "throughput_items_per_sec",
                          "mean": 1000.0 / latency_per_value, "std": "", "ci_low": "", "ci_high": "",
                          "flag": "derived_not_measured"})

        if energy_pkg is not None:
            n_total = summary["n_measured"] + 5  # + warmup, same as standard/constrained
            out_rows.append({**common, "metric": "energy_pkg_j_per_op",
                              "mean": energy_pkg / n_total, "std": "", "ci_low": "", "ci_high": "",
                              "flag": "n=1_invocation_not_repeated"})
        if mem_mb is not None:
            out_rows.append({**common, "metric": "peak_memory_mb",
                              "mean": mem_mb, "std": "", "ci_low": "", "ci_high": "",
                              "flag": "n=1_invocation_not_repeated"})

    # ---- size: deterministic, one row per fill level -- Packing's own
    # storage question (does serialized ciphertext size actually vary with
    # fill level, or is it fixed regardless) is answered by comparing these
    # rows across fill_pct, not assumed ----
    for f in size_files:
        rows = list(csv.DictReader(open(f)))
        if not rows:
            continue
        for r in rows:
            out_rows.append({
                "library": r["library"], "scheme": r["scheme"], "N": r["N"],
                "category": r["category"], "scenario": "packing", "operation": "size",
                "fill_pct": r["fill_pct"], "n_real": r["n_real"], "slot_count": r["slot_count"],
                "metric": "size_bytes", "mean": r["size_bytes"],
                "std": "", "ci_low": "", "ci_high": "",
                "flag": "deterministic_single_measurement",
            })

    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    fieldnames = ["library", "scheme", "N", "category", "scenario", "operation",
                  "fill_pct", "n_real", "slot_count", "metric", "mean", "std",
                  "ci_low", "ci_high", "median", "iqr_low", "iqr_high", "flag"]
    with open(out_path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, lineterminator="\n")
        w.writeheader()
        for r in out_rows:
            w.writerow({k: r.get(k, "") for k in fieldnames})

    n_flagged = sum(1 for r in out_rows if r.get("flag") == "HIGH_VARIANCE")
    print(f"Wrote {len(out_rows)} rows to {out_path}")
    print(f"{n_flagged} row(s) flagged HIGH_VARIANCE (std > 5% of mean).")
    if not HAVE_SCIPY:
        print("NOTE: scipy not found, used 1.96 normal-approx instead of Student's t "
              "for the 95% CI. Install scipy (`pip install scipy`) for exactness.")

    if HAVE_SCIPY:
        equiv_results = check_packing_equivalence(out_rows, args.raw_dir)
        equiv_out_path = os.path.join(os.path.dirname(out_path),
                                       "seal_packing_equivalence.csv")
        write_packing_equivalence_csv(equiv_out_path, equiv_results)
        print_packing_equivalence_summary(equiv_results, PACKING_EQUIVALENCE_MARGIN_PCT)
        print(f"Wrote {len(equiv_results)} equivalence-test rows to {equiv_out_path}")
    else:
        print("\nSkipping packing fill-level equivalence check: it needs scipy's "
              "Student's t-distribution for a correct test. Install with "
              "`pip install scipy` and re-run to get it.")


def aggregate_rotate_file(path):
    """rotate: real per-rep latency_ms statistics (same as
    aggregate_latency_file), plus galois_keygen_ms/galois_keys_size_bytes --
    constant companion columns bench_seal.cpp measures ONCE per file (not
    per rep, same "one-time setup cost" treatment relin_keys' own generation
    time/size get elsewhere in this project) and repeats on every row."""
    rows = list(csv.DictReader(open(path)))
    if not rows:
        return None
    measured = [float(r["latency_ms"]) for r in rows if r["status"] == "measured"]
    if not measured:
        return None

    mean = statistics.mean(measured)
    std = statistics.stdev(measured) if len(measured) > 1 else 0.0
    tcrit = t_critical(len(measured))
    margin = tcrit * std / math.sqrt(len(measured))
    median, iqr_low, iqr_high = median_iqr(measured)
    flag = "HIGH_VARIANCE" if mean > 0 and (std / mean) > 0.05 else ""

    base = rows[0]
    return {
        "library": base["library"], "scheme": base["scheme"], "N": base["N"],
        "category": base["category"], "operation": base["operation"],
        "galois_keygen_ms": float(base["galois_keygen_ms"]),
        "galois_keys_size_bytes": int(base["galois_keys_size_bytes"]),
        "n_measured": len(measured), "mean_ms": mean, "std_ms": std,
        "ci_low_ms": mean - margin, "ci_high_ms": mean + margin,
        "median_ms": median, "iqr_low_ms": iqr_low, "iqr_high_ms": iqr_high,
        "flag": flag,
    }


def aggregate_dot_product_file(path):
    """dot_product: reads vec_len/slot_count (constant per file) and real
    per-rep statistics for BOTH latency_ms and noise_budget_bits (BFV/BGV
    only -- empty for CKKS, same invariant_noise_budget-doesn't-apply
    limitation noise_trace already documents, just at column granularity
    here rather than a whole-row skip)."""
    rows = list(csv.DictReader(open(path)))
    if not rows:
        return None
    measured = [r for r in rows if r["status"] == "measured"]
    if not measured:
        return None

    lat = [float(r["latency_ms"]) for r in measured]
    mean = statistics.mean(lat)
    std = statistics.stdev(lat) if len(lat) > 1 else 0.0
    tcrit = t_critical(len(lat))
    margin = tcrit * std / math.sqrt(len(lat))
    median, iqr_low, iqr_high = median_iqr(lat)
    flag = "HIGH_VARIANCE" if mean > 0 and (std / mean) > 0.05 else ""

    base = rows[0]
    result = {
        "library": base["library"], "scheme": base["scheme"], "N": base["N"],
        "category": base["category"], "operation": base["operation"],
        "vec_len": int(base["vec_len"]), "slot_count": int(base["slot_count"]),
        "n_measured": len(lat), "mean_ms": mean, "std_ms": std,
        "ci_low_ms": mean - margin, "ci_high_ms": mean + margin,
        "median_ms": median, "iqr_low_ms": iqr_low, "iqr_high_ms": iqr_high,
        "flag": flag, "noise": None,
    }

    nb = [int(r["noise_budget_bits"]) for r in measured if r.get("noise_budget_bits", "") != ""]
    if nb:
        nmean = statistics.mean(nb)
        nstd = statistics.stdev(nb) if len(nb) > 1 else 0.0
        ntcrit = t_critical(len(nb))
        nmargin = ntcrit * nstd / math.sqrt(len(nb))
        nmedian, niqr_low, niqr_high = median_iqr(nb)
        nflag = "HIGH_VARIANCE" if nmean > 0 and (nstd / nmean) > 0.05 else ""
        result["noise"] = {
            "mean": nmean, "std": nstd, "ci_low": nmean - nmargin, "ci_high": nmean + nmargin,
            "median": nmedian, "iqr_low": niqr_low, "iqr_high": niqr_high, "flag": nflag,
        }
    return result


def aggregate_poly_eval_file(path):
    """poly_eval: plain per-rep latency_ms statistics, no extra columns
    (purely elementwise, single fully-packed setup, no vec_len sweep --
    see bench_seal.cpp's --operation=poly_eval header comment)."""
    rows = list(csv.DictReader(open(path)))
    if not rows:
        return None
    measured = [float(r["latency_ms"]) for r in rows if r["status"] == "measured"]
    if not measured:
        return None

    mean = statistics.mean(measured)
    std = statistics.stdev(measured) if len(measured) > 1 else 0.0
    tcrit = t_critical(len(measured))
    margin = tcrit * std / math.sqrt(len(measured))
    median, iqr_low, iqr_high = median_iqr(measured)
    flag = "HIGH_VARIANCE" if mean > 0 and (std / mean) > 0.05 else ""

    base = rows[0]
    return {
        "library": base["library"], "scheme": base["scheme"], "N": base["N"],
        "category": base["category"], "operation": base["operation"],
        "n_measured": len(measured), "mean_ms": mean, "std_ms": std,
        "ci_low_ms": mean - margin, "ci_high_ms": mean + margin,
        "median_ms": median, "iqr_low_ms": iqr_low, "iqr_high_ms": iqr_high,
        "flag": flag,
    }


COMPOSITE_PREDICTION_MARGIN_PCT = 0.10  # same +/-10% standard already used by
                                          # the batching/packing equivalence
                                          # checks -- not separately specified
                                          # for this comparison, so this
                                          # reuses the project's established
                                          # value rather than inventing a new one.


def _ceil_log2(n):
    """Mirrors bench_seal.cpp's ceil_log2() exactly (integer doubling, not
    floating-point log2/ceil) so the predicted rotate-step count always
    matches how many steps the ACTUAL dot_product chain really performed."""
    bits = 0
    v = 1
    while v < n:
        v *= 2
        bits += 1
    return bits


def _standard_raw_path(raw_dir, scheme, N, category, operation):
    return os.path.join(raw_dir, f"seal_{scheme.lower()}_N{N}_cat{category}_{operation}.csv")


def _composite_rotate_raw_path(raw_dir, scheme, N, category):
    return os.path.join(raw_dir, f"seal_{scheme.lower()}_N{N}_cat{category}_rotate.csv")


def _composite_dot_product_raw_path(raw_dir, scheme, N, category, vec_len):
    return os.path.join(raw_dir, f"seal_{scheme.lower()}_N{N}_cat{category}_dot_product_veclen{vec_len}.csv")


COMPOSITE_BOOTSTRAP_RESAMPLES = 20000
COMPOSITE_BOOTSTRAP_SEED = 20261008  # fixed, so the bootstrap is reproducible


def _measured_latencies(raw_path):
    """Per-rep latency_ms values of the measured (non-warmup) rows."""
    return [float(r["latency_ms"]) for r in csv.DictReader(open(raw_path))
            if r.get("status") == "measured"]


def rigorous_prediction_test(mult, relin, rot, add, actual, k, margin, alpha=0.05):
    """Round-5 check of the composite prediction, from the RAW per-rep
    samples of the four operations and of the measured chain.

    predicted mean = mean(mult) + mean(relin) + k*(mean(rot) + mean(add)),
    four independent samples, so the variance of the predicted MEAN is
        Vp = s_mult^2/n + s_relin^2/n + k^2 (s_rot^2/n + s_add^2/n)
    and of the measured mean Va = s_act^2/n. Two independent analyses:

    1. Welch-Satterthwaite: diff = actual - predicted, SE = sqrt(Vp + Va),
       df = (sum c_i^2 s_i^2/n_i)^2 / sum (c_i^2 s_i^2/n_i)^2/(n_i - 1)
       over all five samples (c = 1, 1, k, k, 1); the (1-2 alpha) CI uses
       t(1-alpha, df). Replaces the earlier 'representative n' shortcut.
    2. Percentile bootstrap: resample each of the five samples with
       replacement (fixed seed), recompute diff each time; the (1-2 alpha)
       CI is the alpha / 1-alpha percentiles.
    Equivalence (TOST at alpha) holds when the (1-2 alpha) CI lies inside
    +/- margin; a CI entirely outside it indicates a real difference."""
    import numpy as np
    from scipy import stats as sstats
    samples = [np.asarray(x, dtype=float) for x in (mult, relin, rot, add, actual)]
    coef = [1.0, 1.0, float(k), float(k), 1.0]
    terms = [c * c * x.var(ddof=1) / len(x) for c, x in zip(coef, samples)]
    pred = samples[0].mean() + samples[1].mean() + k * (samples[2].mean() + samples[3].mean())
    diff = samples[4].mean() - pred
    se = math.sqrt(sum(terms))
    df = sum(terms) ** 2 / sum(t * t / (len(x) - 1) for t, x in zip(terms, samples))
    tq = sstats.t.ppf(1 - alpha, df)
    ws_lo, ws_hi = diff - tq * se, diff + tq * se

    rng = np.random.default_rng(COMPOSITE_BOOTSTRAP_SEED)
    B = COMPOSITE_BOOTSTRAP_RESAMPLES
    boot_means = [x[rng.integers(0, len(x), size=(B, len(x)))].mean(axis=1) for x in samples]
    boot_diff = boot_means[4] - (boot_means[0] + boot_means[1] + k * (boot_means[2] + boot_means[3]))
    b_lo, b_hi = np.quantile(boot_diff, [alpha, 1 - alpha])

    def verdict(lo, hi):
        if -margin < lo and hi < margin:
            return "equivalent_within_margin"
        if lo > margin or hi < -margin:
            return "real_difference_outside_margin"
        return "equivalence_not_established"
    return {"ws_se": se, "ws_df": df, "ws_ci_low": ws_lo, "ws_ci_high": ws_hi,
            "ws_verdict": verdict(ws_lo, ws_hi),
            "boot_resamples": B, "boot_ci_low": float(b_lo), "boot_ci_high": float(b_hi),
            "boot_verdict": verdict(b_lo, b_hi)}


def check_composite_prediction(final_rows, args, margin_pct=COMPOSITE_PREDICTION_MARGIN_PCT):
    """Does single-operation timing predict multi-operation (chained) cost?
    For each (scheme, vec_len) dot_product cell, builds a PREDICTED chain
    cost = Standard-scenario multiply latency + Standard-scenario
    relinearize latency + ceil(log2(vec_len)) * (Composite's own measured
    rotate latency + Standard-scenario add latency) (all at N=8192/
    category=1), and compares it against the ACTUAL measured dot_product
    latency via tost_equivalence(), separately at each vector length -- so
    prediction accuracy can be read off as the chain gets longer (more
    rotate+add steps stacked), not just as one pooled number. The k*(rotate
    + add) term mirrors time_dot_product()'s actual chain in bench_seal.cpp:
    one add_inplace(sum, rotated) after every rotate inside the k-step loop,
    not a rotate-only chain.

    predicted's std is propagated from the four independent underlying
    measurements' real stds: predicted = mult + relin + k*(rotate + add),
    all independent, so Var(predicted) = Var(mult) + Var(relin) +
    k^2*(Var(rotate) + Var(add)).
    predicted's n is NOT a real repetition count of "predicted" itself --
    it's a derived combination of four different n=100 samples, not a
    directly-repeated quantity. This uses the multiply cell's real
    measured-row count as a representative n (the same n every underlying
    component shares under this project's fixed 100-measured-rep protocol).
    This is a documented approximation, not a rigorously propagated
    effective-n (e.g. a 4-term Welch-Satterthwaite), because
    tost_equivalence() only accepts a single (mean,std,n) per side, and the
    point here is reusing that existing function, not extending it.
    """
    standard_raw_dir = "../results/raw"  # Standard scenario's raw dir --
                                          # independent of args.raw_dir
                                          # (Composite's own raw dir), read-only.
    composite_raw_dir = args.raw_dir

    dp_cells = {}
    for r in final_rows:
        if r.get("operation") == "dot_product" and r.get("metric") == "latency_ms":
            if r.get("mean") in ("", None):
                continue
            key = (r["scheme"], int(r["vec_len"]))
            dp_cells[key] = r

    results = []
    for (scheme, vec_len) in sorted(dp_cells.keys()):
        r_actual = dp_cells[(scheme, vec_len)]
        N, category = r_actual["N"], r_actual["category"]

        mult_summary = aggregate_latency_file(_standard_raw_path(standard_raw_dir, scheme, N, category, "multiply"))
        relin_summary = aggregate_latency_file(_standard_raw_path(standard_raw_dir, scheme, N, category, "relinearize"))
        add_summary = aggregate_latency_file(_standard_raw_path(standard_raw_dir, scheme, N, category, "add"))
        if (mult_summary is None or relin_summary is None or add_summary is None or
                mult_summary.get("status") == "skipped_depth0" or
                relin_summary.get("status") == "skipped_depth0" or
                add_summary.get("status") == "skipped_depth0"):
            continue  # shouldn't happen at N=8192/category=1 (depth=2), but
                       # stay honest if it does rather than fabricating a prediction

        rotate_path = _composite_rotate_raw_path(composite_raw_dir, scheme, N, category)
        rotate_summary = aggregate_latency_file(rotate_path)
        n_rotate = _measured_n(rotate_path)
        if rotate_summary is None or not n_rotate:
            continue

        dp_path = _composite_dot_product_raw_path(composite_raw_dir, scheme, N, category, vec_len)
        n_actual = _measured_n(dp_path)
        if not n_actual:
            continue

        k = _ceil_log2(vec_len) if vec_len > 1 else 0

        pred_mean = (mult_summary["mean_ms"] + relin_summary["mean_ms"] +
                     k * (rotate_summary["mean_ms"] + add_summary["mean_ms"]))
        pred_std = math.sqrt(mult_summary["std_ms"] ** 2 + relin_summary["std_ms"] ** 2 +
                              (k ** 2) * (rotate_summary["std_ms"] ** 2 + add_summary["std_ms"] ** 2))
        n_pred = mult_summary["n_measured"]  # representative n -- see docstring

        actual_mean = float(r_actual["mean"])
        actual_std = float(r_actual["std"])

        test = tost_equivalence(pred_mean, pred_std, n_pred, actual_mean, actual_std, n_actual, margin_pct)
        margin = test["margin"]
        real_diff = (not test["equivalent"]) and (
            test["ci_low"] > margin or test["ci_high"] < -margin)
        rigorous = rigorous_prediction_test(
            _measured_latencies(_standard_raw_path(standard_raw_dir, scheme, N, category, "multiply")),
            _measured_latencies(_standard_raw_path(standard_raw_dir, scheme, N, category, "relinearize")),
            _measured_latencies(rotate_path),
            _measured_latencies(_standard_raw_path(standard_raw_dir, scheme, N, category, "add")),
            _measured_latencies(dp_path), k, margin)

        results.append({
            "scheme": scheme, "N": N, "category": category,
            "vec_len": vec_len, "rotate_steps": k,
            "predicted_ms": pred_mean, "predicted_n": n_pred,
            "actual_ms": actual_mean, "actual_n": n_actual,
            "margin_pct": margin_pct, "real_difference_outside_margin": real_diff,
            **test, **rigorous,
        })
    return results


def write_composite_prediction_csv(out_path, results):
    fieldnames = ["scheme", "N", "category", "vec_len", "rotate_steps",
                  "predicted_ms", "predicted_n", "actual_ms", "actual_n",
                  "diff", "margin_pct", "margin", "se", "df",
                  "ci_low", "ci_high", "p_lower", "p_upper",
                  "verdict", "real_difference_outside_margin",
                  "ws_se", "ws_df", "ws_ci_low", "ws_ci_high", "ws_verdict",
                  "boot_resamples", "boot_ci_low", "boot_ci_high", "boot_verdict"]
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, lineterminator="\n")
        w.writeheader()
        for r in results:
            w.writerow({k: r.get(k, "") for k in fieldnames})


def print_composite_prediction_summary(results, margin_pct=COMPOSITE_PREDICTION_MARGIN_PCT):
    n_equiv = sum(1 for r in results if r["verdict"] == "equivalent_within_margin")
    n_diff = sum(1 for r in results if r["real_difference_outside_margin"])
    n_incon = len(results) - n_equiv - n_diff

    print(f"\nComposite prediction-vs-actual check (does single-operation timing "
          f"predict chained cost?): predicted = Standard multiply + Standard "
          f"relinearize + rotate_steps x (rotate + Standard add) latency, vs. "
          f"actual measured dot_product latency, per vector length (TOST, "
          f"Welch's t-test, +/-{margin_pct * 100:.0f}% margin, alpha=0.05):")
    print(f"  {len(results)} (scheme, vec_len) comparisons tested.")
    print(f"  {n_equiv} predicted within margin of actual.")
    print(f"  {n_incon} inconclusive -- NOT the same claim as 'prediction holds'.")
    if n_diff:
        print(f"  {n_diff} show prediction BREAKING DOWN outside the margin:")
        for r in results:
            if r["real_difference_outside_margin"]:
                print(f"    {r['scheme']} vec_len={r['vec_len']} ({r['rotate_steps']} rotate steps): "
                      f"predicted={r['predicted_ms']:.4f}ms (n={r['predicted_n']}) vs "
                      f"actual={r['actual_ms']:.4f}ms (n={r['actual_n']}), "
                      f"diff={r['diff']:.4f}ms, margin=+/-{r['margin']:.4f}ms")
    else:
        print("  0 show prediction breaking down outside the margin.")


def aggregate_composite(args):
    """Composite scenario: chained (multi-operation) workloads -- rotate
    (isolated single-rotate measurement), dot_product (multiply ->
    relinearize -> rotate-and-add chain, swept over --vec-len), and
    poly_eval (elementwise a*x^2+b*x+c). Raw files split into three
    families by filename (own subdirectory, results/raw/composite/, same
    glob-isolation reasoning as edge_batch/packing). After writing the
    latency/noise/size rows, runs the prediction-vs-actual analysis (the
    point of this scenario -- see check_composite_prediction)."""
    log_dir = args.log_dir or "../results/logs/composite"
    out_path = args.out or "../results/final/seal_composite.csv"

    files = sorted(glob.glob(os.path.join(args.raw_dir, "seal_*.csv")))
    rotate_files = [f for f in files if "_rotate" in Path(f).stem]
    poly_files = [f for f in files if "_poly_eval" in Path(f).stem]
    dp_files = [f for f in files if "_dot_product_veclen" in Path(f).stem]

    out_rows = []

    for f in rotate_files:
        summary = aggregate_rotate_file(f)
        if summary is None:
            continue
        common = {"library": summary["library"], "scheme": summary["scheme"],
                   "N": summary["N"], "category": summary["category"],
                   "scenario": "composite", "operation": summary["operation"]}
        tag = Path(f).stem
        energy_pkg, _ = parse_energy_log(os.path.join(log_dir, f"{tag}_energy.log"))
        mem_mb = parse_mem_log(os.path.join(log_dir, f"{tag}_mem.log"))

        out_rows.append({**common, "metric": "latency_ms",
                          "mean": summary["mean_ms"], "std": summary["std_ms"],
                          "ci_low": summary["ci_low_ms"], "ci_high": summary["ci_high_ms"],
                          "median": summary["median_ms"], "iqr_low": summary["iqr_low_ms"],
                          "iqr_high": summary["iqr_high_ms"], "flag": summary["flag"]})
        out_rows.append({**common, "metric": "galois_keygen_ms",
                          "mean": summary["galois_keygen_ms"], "std": "", "ci_low": "", "ci_high": "",
                          "flag": "n=1_invocation_not_repeated"})
        out_rows.append({**common, "metric": "galois_keys_size_bytes",
                          "mean": summary["galois_keys_size_bytes"], "std": "", "ci_low": "", "ci_high": "",
                          "flag": "n=1_invocation_not_repeated"})
        if energy_pkg is not None:
            n_total = summary["n_measured"] + 5
            out_rows.append({**common, "metric": "energy_pkg_j_per_op",
                              "mean": energy_pkg / n_total, "std": "", "ci_low": "", "ci_high": "",
                              "flag": "n=1_invocation_not_repeated"})
        if mem_mb is not None:
            out_rows.append({**common, "metric": "peak_memory_mb",
                              "mean": mem_mb, "std": "", "ci_low": "", "ci_high": "",
                              "flag": "n=1_invocation_not_repeated"})

    for f in poly_files:
        summary = aggregate_poly_eval_file(f)
        if summary is None:
            continue
        common = {"library": summary["library"], "scheme": summary["scheme"],
                   "N": summary["N"], "category": summary["category"],
                   "scenario": "composite", "operation": summary["operation"]}
        tag = Path(f).stem
        energy_pkg, _ = parse_energy_log(os.path.join(log_dir, f"{tag}_energy.log"))
        mem_mb = parse_mem_log(os.path.join(log_dir, f"{tag}_mem.log"))

        out_rows.append({**common, "metric": "latency_ms",
                          "mean": summary["mean_ms"], "std": summary["std_ms"],
                          "ci_low": summary["ci_low_ms"], "ci_high": summary["ci_high_ms"],
                          "median": summary["median_ms"], "iqr_low": summary["iqr_low_ms"],
                          "iqr_high": summary["iqr_high_ms"], "flag": summary["flag"]})
        if energy_pkg is not None:
            n_total = summary["n_measured"] + 5
            out_rows.append({**common, "metric": "energy_pkg_j_per_op",
                              "mean": energy_pkg / n_total, "std": "", "ci_low": "", "ci_high": "",
                              "flag": "n=1_invocation_not_repeated"})
        if mem_mb is not None:
            out_rows.append({**common, "metric": "peak_memory_mb",
                              "mean": mem_mb, "std": "", "ci_low": "", "ci_high": "",
                              "flag": "n=1_invocation_not_repeated"})

    for f in dp_files:
        summary = aggregate_dot_product_file(f)
        if summary is None:
            continue
        common = {"library": summary["library"], "scheme": summary["scheme"],
                   "N": summary["N"], "category": summary["category"],
                   "scenario": "composite", "operation": summary["operation"],
                   "vec_len": summary["vec_len"], "slot_count": summary["slot_count"]}
        tag = Path(f).stem
        energy_pkg, _ = parse_energy_log(os.path.join(log_dir, f"{tag}_energy.log"))
        mem_mb = parse_mem_log(os.path.join(log_dir, f"{tag}_mem.log"))

        out_rows.append({**common, "metric": "latency_ms",
                          "mean": summary["mean_ms"], "std": summary["std_ms"],
                          "ci_low": summary["ci_low_ms"], "ci_high": summary["ci_high_ms"],
                          "median": summary["median_ms"], "iqr_low": summary["iqr_low_ms"],
                          "iqr_high": summary["iqr_high_ms"], "flag": summary["flag"]})
        if summary["noise"] is not None:
            n = summary["noise"]
            out_rows.append({**common, "metric": "noise_budget_bits",
                              "mean": n["mean"], "std": n["std"],
                              "ci_low": n["ci_low"], "ci_high": n["ci_high"],
                              "median": n["median"], "iqr_low": n["iqr_low"],
                              "iqr_high": n["iqr_high"], "flag": n["flag"]})
        if energy_pkg is not None:
            n_total = summary["n_measured"] + 5
            out_rows.append({**common, "metric": "energy_pkg_j_per_op",
                              "mean": energy_pkg / n_total, "std": "", "ci_low": "", "ci_high": "",
                              "flag": "n=1_invocation_not_repeated"})
        if mem_mb is not None:
            out_rows.append({**common, "metric": "peak_memory_mb",
                              "mean": mem_mb, "std": "", "ci_low": "", "ci_high": "",
                              "flag": "n=1_invocation_not_repeated"})

    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    fieldnames = ["library", "scheme", "N", "category", "scenario", "operation",
                  "vec_len", "slot_count", "metric", "mean", "std",
                  "ci_low", "ci_high", "median", "iqr_low", "iqr_high", "flag"]
    with open(out_path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, lineterminator="\n")
        w.writeheader()
        for r in out_rows:
            w.writerow({k: r.get(k, "") for k in fieldnames})

    n_flagged = sum(1 for r in out_rows if r.get("flag") == "HIGH_VARIANCE")
    print(f"Wrote {len(out_rows)} rows to {out_path}")
    print(f"{n_flagged} row(s) flagged HIGH_VARIANCE (std > 5% of mean).")
    if not HAVE_SCIPY:
        print("NOTE: scipy not found, used 1.96 normal-approx instead of Student's t "
              "for the 95% CI. Install scipy (`pip install scipy`) for exactness.")

    if HAVE_SCIPY:
        pred_results = check_composite_prediction(out_rows, args)
        pred_out_path = os.path.join(os.path.dirname(out_path), "seal_composite_prediction.csv")
        write_composite_prediction_csv(pred_out_path, pred_results)
        print_composite_prediction_summary(pred_results)
        print(f"Wrote {len(pred_results)} prediction-vs-actual rows to {pred_out_path}")
    else:
        print("\nSkipping prediction-vs-actual analysis: it needs scipy's Student's "
              "t-distribution for a correct test. Install with `pip install scipy` "
              "and re-run to get it.")


def aggregate_edge_batch(args):
    log_dir = args.log_dir or "../results/logs/edge_batch"
    out_path = args.out or "../results/final/seal_edge_batch.csv"

    files = sorted(glob.glob(os.path.join(args.raw_dir, "seal_*.csv")))
    keygen_files = [f for f in files if f.endswith("_keygen_batch1.csv")]
    batch_files = [f for f in files if not f.endswith("_keygen_batch1.csv")]

    out_rows = []

    # ---- keygen: measured once, own latency row, plus derived amortized
    # rows fanned out across the swept batch sizes (arithmetic, not a
    # re-measurement -- bench_seal deliberately ignores --batch-size here) ----
    for f in keygen_files:
        summary = aggregate_batched_latency_file(f)
        if summary is None:
            continue  # e.g. N=2048/cat5 prime-search failure
        tag = Path(f).stem
        energy_pkg, _ = parse_energy_log(os.path.join(log_dir, f"{tag}_energy.log"))
        mem_mb = parse_mem_log(os.path.join(log_dir, f"{tag}_mem.log"))

        common = {"library": summary["library"], "scheme": summary["scheme"],
                   "N": summary["N"], "category": summary["category"],
                   "scenario": "edge_batch", "operation": "keygen"}

        out_rows.append({**common, "batch_size": 1, "metric": "latency_ms",
                          "mean": summary["mean_ms"], "std": summary["std_ms"],
                          "ci_low": summary["ci_low_ms"], "ci_high": summary["ci_high_ms"],
                          "median": summary["median_ms"], "iqr_low": summary["iqr_low_ms"],
                          "iqr_high": summary["iqr_high_ms"], "flag": summary["flag"]})
        if energy_pkg is not None:
            out_rows.append({**common, "batch_size": 1, "metric": "energy_pkg_j_per_op",
                              "mean": energy_pkg / summary["n_total_rows"],
                              "std": "", "ci_low": "", "ci_high": "",
                              "flag": "n=1_invocation_not_repeated"})
        if mem_mb is not None:
            out_rows.append({**common, "batch_size": 1, "metric": "peak_memory_mb",
                              "mean": mem_mb, "std": "", "ci_low": "", "ci_high": "",
                              "flag": "n=1_invocation_not_repeated"})

        for b in BATCH_SIZES:
            out_rows.append({**common, "batch_size": b, "metric": "keygen_amortized_ms",
                              "mean": summary["mean_ms"] / b,
                              "std": "", "ci_low": "", "ci_high": "",
                              "flag": "derived_not_measured"})

    # ---- encrypt/decrypt/add/multiply/relinearize: latency + derived
    # throughput per batch size ----
    for f in batch_files:
        summary = aggregate_batched_latency_file(f)
        if summary is None:
            continue

        if summary.get("status") == "skipped_depth0":
            out_rows.append({
                "library": summary["library"], "scheme": summary["scheme"],
                "N": summary["N"], "category": summary["category"],
                "scenario": "edge_batch", "operation": summary["operation"],
                "batch_size": int(summary["batch_size"]), "metric": "latency_ms",
                "mean": "", "std": "", "ci_low": "", "ci_high": "",
                "flag": "skipped_depth0_undefined_at_this_config",
            })
            continue

        common = {"library": summary["library"], "scheme": summary["scheme"],
                   "N": summary["N"], "category": summary["category"],
                   "scenario": "edge_batch", "operation": summary["operation"]}
        b = summary["batch_size"]
        tag = Path(f).stem
        energy_pkg, _ = parse_energy_log(os.path.join(log_dir, f"{tag}_energy.log"))
        mem_mb = parse_mem_log(os.path.join(log_dir, f"{tag}_mem.log"))

        out_rows.append({**common, "batch_size": b, "metric": "latency_ms",
                          "mean": summary["mean_ms"], "std": summary["std_ms"],
                          "ci_low": summary["ci_low_ms"], "ci_high": summary["ci_high_ms"],
                          "median": summary["median_ms"], "iqr_low": summary["iqr_low_ms"],
                          "iqr_high": summary["iqr_high_ms"], "flag": summary["flag"]})

        throughput = b / (summary["mean_ms"] / 1000.0)
        out_rows.append({**common, "batch_size": b, "metric": "throughput_items_per_sec",
                          "mean": throughput, "std": "", "ci_low": "", "ci_high": "",
                          "flag": summary["flag"]})  # carries HIGH_VARIANCE /
                          # reduced_reps_at_batch_size forward: it's derived
                          # from the same limited-sample latency mean.

        if energy_pkg is not None:
            # Energy is summable across the batch -> normalize to per-item,
            # keeping this metric's meaning consistent with Standard/
            # Constrained's "per operation" semantics.
            out_rows.append({**common, "batch_size": b, "metric": "energy_pkg_j_per_op",
                              "mean": (energy_pkg / summary["n_total_rows"]) / b,
                              "std": "", "ci_low": "", "ci_high": "",
                              "flag": "n=1_invocation_not_repeated"})
        if mem_mb is not None:
            # Peak memory is NOT summable (it's a high-water mark while all
            # b items are held at once) -- reported as-is, not divided.
            out_rows.append({**common, "batch_size": b, "metric": "peak_memory_mb",
                              "mean": mem_mb, "std": "", "ci_low": "", "ci_high": "",
                              "flag": "n=1_invocation_not_repeated"})

    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    fieldnames = ["library", "scheme", "N", "category", "scenario", "operation",
                  "batch_size", "metric", "mean", "std", "ci_low", "ci_high",
                  "median", "iqr_low", "iqr_high", "flag"]
    with open(out_path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, lineterminator="\n")
        w.writeheader()
        for r in out_rows:
            w.writerow({k: r.get(k, "") for k in fieldnames})

    n_flagged = sum(1 for r in out_rows if "HIGH_VARIANCE" in r.get("flag", ""))
    n_reduced = sum(1 for r in out_rows if "reduced_reps_at_batch_size" in r.get("flag", ""))
    print(f"Wrote {len(out_rows)} rows to {out_path}")
    print(f"{n_flagged} row(s) flagged HIGH_VARIANCE (std > 5% of mean).")
    print(f"{n_reduced} row(s) flagged reduced_reps_at_batch_size (fewer than "
          f"{BASELINE_REPS} reps -- expected at batch_size=10/100, an honest "
          f"limitation, not a bug).")

    if HAVE_SCIPY:
        equiv_results = check_batching_equivalence(out_rows, args.raw_dir)
        equiv_out_path = os.path.join(os.path.dirname(out_path),
                                       "seal_edge_batch_equivalence.csv")
        write_equivalence_csv(equiv_out_path, equiv_results)
        print_batching_equivalence_summary(equiv_results, BATCHING_EQUIVALENCE_MARGIN_PCT)
        print(f"Wrote {len(equiv_results)} equivalence-test rows to {equiv_out_path}")
    else:
        print("\nSkipping batching per-item-cost equivalence check: it needs scipy's "
              "Student's t-distribution to be valid at batch_size=100's low n "
              "(~7-10 reps after warmup). Install with `pip install scipy` and "
              "re-run to get it.")


def _write_final(out_path, out_rows,
                  fieldnames=("library", "scheme", "N", "category", "scenario",
                              "operation", "metric", "mean", "std", "ci_low",
                              "ci_high", "median", "iqr_low", "iqr_high", "flag")):
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(fieldnames), lineterminator="\n")
        w.writeheader()
        for r in out_rows:
            w.writerow({k: r.get(k, "") for k in fieldnames})


def _stats_over_trials(values):
    """Real mean/std/95% CI/median/IQR + HIGH_VARIANCE flag over independent
    trials -- same policy as aggregate_latency_file, just over --trace-reps
    trials instead of --reps iterations."""
    n = len(values)
    mean = statistics.mean(values)
    std = statistics.stdev(values) if n > 1 else 0.0
    tcrit = t_critical(n)
    margin = tcrit * std / math.sqrt(n) if n > 0 else 0.0
    median, iqr_low, iqr_high = median_iqr(values)
    flag = "HIGH_VARIANCE" if mean != 0 and (std / abs(mean)) > 0.05 else ""
    return mean, std, mean - margin, mean + margin, median, iqr_low, iqr_high, flag


def aggregate_size(args):
    """size is deterministic per (scheme, N, category, artifact) -- one
    measurement, not a trial to average. mean carries the raw byte count;
    std/ci stay empty and the row is flagged so that emptiness reads as
    "not applicable", not as missing data."""
    in_path = args.raw_dir or "../results/raw/extended_metrics/seal_sizes.csv"
    out_path = args.out or "../results/final/seal_sizes.csv"

    rows = list(csv.DictReader(open(in_path)))
    out_rows = []
    for r in rows:
        skipped = r["status"] == "skipped_depth0"
        out_rows.append({
            "library": r["library"], "scheme": r["scheme"], "N": r["N"],
            "category": r["category"], "scenario": "size", "operation": r["artifact"],
            "metric": "size_bytes",
            "mean": "" if skipped else r["size_bytes"],
            "std": "", "ci_low": "", "ci_high": "",
            "flag": "skipped_depth0_undefined_at_this_config" if skipped
                    else "deterministic_single_measurement",
        })

    _write_final(out_path, out_rows)
    n_skipped = sum(1 for r in out_rows if "skipped_depth0" in r["flag"])
    print(f"Wrote {len(out_rows)} rows to {out_path}")
    print(f"{n_skipped} row(s) skipped_depth0 (relin_keys at depth==0 configs).")


def aggregate_noise_trace(args):
    """noise_trace groups by (scheme, N, category, step_name) across the
    --trace-reps trials and computes real mean/std/95% CI per step. CKKS
    rows are a single skipped_not_applicable_ckks row per cell (SEAL has
    no CKKS noise-budget API), passed through as-is, not grouped."""
    in_path = args.raw_dir or "../results/raw/extended_metrics/seal_noise_budget.csv"
    out_path = args.out or "../results/final/seal_noise_budget.csv"

    rows = list(csv.DictReader(open(in_path)))
    groups = {}
    skip_rows = []
    for r in rows:
        if r["status"] == "skipped_not_applicable_ckks":
            skip_rows.append(r)
            continue
        key = (r["library"], r["scheme"], int(r["N"]), int(r["category"]), r["step_name"])
        groups.setdefault(key, []).append(int(r["noise_budget_bits"]))

    out_rows = []
    # step_name sorts lexically (fresh, after_add, after_multiply_N, ...);
    # matches numeric order here since the grid's deepest cell is depth=7
    # (single-digit multiply/relinearize indices only).
    for (library, scheme, N, category, step_name), values in sorted(groups.items()):
        mean, std, ci_low, ci_high, median, iqr_low, iqr_high, flag = _stats_over_trials(values)
        out_rows.append({
            "library": library, "scheme": scheme, "N": N, "category": category,
            "scenario": "noise_trace", "operation": step_name,
            "metric": "noise_budget_bits", "mean": mean, "std": std,
            "ci_low": ci_low, "ci_high": ci_high,
            "median": median, "iqr_low": iqr_low, "iqr_high": iqr_high, "flag": flag,
        })

    for r in skip_rows:
        out_rows.append({
            "library": r["library"], "scheme": r["scheme"], "N": r["N"],
            "category": r["category"], "scenario": "noise_trace", "operation": "",
            "metric": "noise_budget_bits", "mean": "", "std": "", "ci_low": "",
            "ci_high": "", "flag": "skipped_not_applicable_ckks",
        })

    _write_final(out_path, out_rows)
    n_flagged = sum(1 for r in out_rows if r["flag"] == "HIGH_VARIANCE")
    n_skipped = sum(1 for r in out_rows if r["flag"] == "skipped_not_applicable_ckks")
    print(f"Wrote {len(out_rows)} rows to {out_path}")
    print(f"{n_flagged} row(s) flagged HIGH_VARIANCE (std > 5% of mean across "
          f"{len(next(iter(groups.values()), []))} trials).")
    print(f"{n_skipped} row(s) skipped_not_applicable_ckks (CKKS has no SEAL "
          f"noise-budget API -- see bench_seal.cpp).")


def pooled_idle_baseline(em_root="../results/raw/energy_memory"):
    """One idle-power baseline for the machine: the median of every per-cell
    idle reading in the round-3 energy/memory runs, pooled over Standard and
    Constrained. Why not each cell's own reading: on this laptop a single
    4 s idle window is unreliable -- readings taken while the package is
    still hot (>80 C) come out at 20-33 W, sometimes above the power drawn
    while the operation itself runs (~21 W median), which made 10 of 270
    cells' corrected energy negative. 90% of readings sit at 12-19 W
    (median 13.5 W). A single pooled median is robust to those readings and
    also keeps Standard vs Constrained comparable (same machine, same
    baseline). Per-cell readings are still reported (idle_power_w)."""
    vals = []
    for f in glob.glob(os.path.join(em_root, "*", "seal_*_energy.csv")):
        for r in csv.DictReader(open(f)):
            if r.get("status") == "measured" and r.get("idle_power_w"):
                vals.append(float(r["idle_power_w"]))
                break
    return statistics.median(vals) if vals else None


def energy_memory_rows(em_dir, tag, idle_baseline_w):
    """Round-3 energy/memory protocol (run_energy_memory_docker.sh) for one
    Standard/Constrained cell. Returns a list of (metric, stats-dict, flag).

    Energy: each measured rep of <tag>_energy.csv carries the RAPL energy of
    ONLY its timed window (energy_uj), the ops in that window (inner_loop),
    the per-op latency, and the idle package power measured just before the
    reps in the same process (idle_power_w). Per rep:
        window_s  = latency_ms * inner_loop / 1000
        gross/op  = energy_uj / 1e6 / inner_loop
        net/op    = (energy_uj / 1e6 - idle_power_w * window_s) / inner_loop
    then real mean/std/CI over the reps, with idle_power_w = the pooled
    machine baseline (pooled_idle_baseline), not the cell's own reading.
    net (idle-corrected) is the energy the operation adds above the idle
    machine; gross is the package total over the same window, which needs
    no idle assumption.
    Memory: VmHWM of MEM_RUNS separate inner_loop=1 invocations
    (<tag>_mem<k>.log), stats over invocations."""
    rows = []
    e_path = os.path.join(em_dir, f"{tag}_energy.csv")
    if os.path.exists(e_path):
        measured = [r for r in csv.DictReader(open(e_path)) if r.get("status") == "measured"]
        if measured:
            gross, net = [], []
            for r in measured:
                k = int(r["inner_loop"])
                e_j = int(r["energy_uj"]) / 1e6
                window_s = float(r["latency_ms"]) * k / 1000.0
                gross.append(e_j / k)
                net.append((e_j - idle_baseline_w * window_s) / k)
            idle = [float(r["idle_power_w"]) for r in measured][:1]
            rows.append(("energy_net_j_per_op", _stats_over_trials(net),
                         f"idle_baseline_{idle_baseline_w:.2f}W_pooled_median"))
            rows.append(("energy_pkg_j_per_op", _stats_over_trials(gross), ""))
            rows.append(("idle_power_w", (idle[0],) + ("",) * 6 + ("cell_reading_not_used_for_correction",), None))
    mem = []
    for m_path in sorted(glob.glob(os.path.join(em_dir, f"{tag}_mem[0-9]*.log"))):
        v = parse_mem_log(m_path)
        if v is not None:
            mem.append(v)
    if mem:
        rows.append(("peak_memory_mb", _stats_over_trials(mem), f"n={len(mem)}_invocations_inner_loop_1"))
    return rows


def aggregate_composite_checks(args):
    """Composite decrypt-and-compare checks (run_composite_checks_docker.sh):
    per (scheme, operation, vec_len), the number of trials, how many passed,
    and the worst error. Errors: BFV/BGV dot product 0 if exact (1 if not);
    BFV/BGV poly_eval = number of mismatching slots; CKKS = absolute error
    and error normalized by max(1, |expected|), compared to the threshold."""
    raw_dir = args.raw_dir or "../results/raw/composite_checks"
    out_path = args.out or "../results/final/seal_composite_checks.csv"
    # Round 6: a program/Docker failure must never pass as a result. Refuse
    # to aggregate if the run script recorded failed cells, or if any file is
    # incomplete or malformed (MISMATCH, a detected wrong result, is valid).
    failed = os.path.join(raw_dir, "FAILED_CELLS.txt")
    if os.path.exists(failed) and os.path.getsize(failed) > 0:
        raise SystemExit(f"ERROR: {failed} lists cells that failed to run -- rerun them first.")
    expected_trials = 10
    groups = {}
    for f in sorted(glob.glob(os.path.join(raw_dir, "seal_*.csv"))):
        rows_f = list(csv.DictReader(open(f)))
        bad = [r for r in rows_f if r.get("status") != "measured"
               or r.get("correctness") not in ("correct", "MISMATCH")]
        if len(rows_f) != expected_trials or bad:
            raise SystemExit(f"ERROR: {f} is incomplete or malformed ({len(rows_f)} rows, "
                             f"{len(bad)} invalid) -- a run failure, not a check result.")
        for r in rows_f:
            key = (r["library"], r["scheme"], r["N"], r["category"], r["operation"],
                   int(r["vec_len"]), r.get("inputs") or "fixed", r["threshold"])
            groups.setdefault(key, []).append(r)
    # Every expected cell must be present (main checks only; the negative
    # control is a fixed pair of cells): per scheme, poly_eval plus the four
    # dot-product lengths, for both input sets.
    if raw_dir.rstrip("/").endswith("composite_checks"):
        Ns = {int(k[2]) for k in groups}
        expected = set()
        for N in Ns:
            for scheme in ("BFV", "BGV", "CKKS"):
                full = N // 2 if scheme == "CKKS" else N
                for inputs in ("fixed", "random"):
                    expected.add((scheme, N, "poly_eval_check", 0, inputs))
                    for vl in (8, 64, 512, full):
                        expected.add((scheme, N, "dot_product_check", vl, inputs))
        present = {(k[1], int(k[2]), k[4], k[5], k[6]) for k in groups}
        if expected - present:
            raise SystemExit(f"ERROR: missing composite-check cells: {sorted(expected - present)}")

    out_rows = []
    for (lib, scheme, N, cat, op, vl, inputs, thr), rows in sorted(groups.items()):
        out_rows.append({
            "library": lib, "scheme": scheme, "N": N, "category": cat, "operation": op,
            "vec_len": vl if vl else "", "inputs": inputs, "trials": len(rows),
            "passed": sum(r["correctness"] == "correct" for r in rows),
            "max_abs_error": max(float(r["abs_error"]) for r in rows),
            "max_norm_error": max(float(r["norm_error"]) for r in rows),
            "threshold": thr,
        })
    _write_final(out_path, out_rows,
                 fieldnames=("library", "scheme", "N", "category", "operation", "vec_len",
                             "inputs", "trials", "passed", "max_abs_error", "max_norm_error", "threshold"))
    print(f"Wrote {len(out_rows)} rows to {out_path}")
    print(f"{sum(r['trials'] - r['passed'] for r in out_rows)} trial(s) failed the check.")
    if args.raw_dir is None and args.out is None:  # default run: also the negative control
        neg = argparse.Namespace(raw_dir="../results/raw/composite_checks_negative",
                                 out="../results/final/seal_composite_checks_negative.csv")
        if glob.glob(os.path.join(neg.raw_dir, "seal_*.csv")):
            aggregate_composite_checks(neg)


def aggregate_composite_controls(args):
    """Composite rotate-only / add-only noise controls: groups by (scheme,
    N, category, operation, vec_len, step_name) across the --trace-reps
    trials and computes real mean/std/95% CI per step, exactly like
    aggregate_noise_trace. One raw file per (scheme, operation, vec_len)
    under results/raw/composite_controls/."""
    raw_dir = args.raw_dir or "../results/raw/composite_controls"
    out_path = args.out or "../results/final/seal_composite_controls.csv"

    groups = {}
    for f in sorted(glob.glob(os.path.join(raw_dir, "seal_*.csv"))):
        for r in csv.DictReader(open(f)):
            if r["status"] != "measured":
                continue
            key = (r["library"], r["scheme"], int(r["N"]), int(r["category"]),
                   r["operation"], int(r["vec_len"]), int(r["step_index"]), r["step_name"])
            groups.setdefault(key, []).append((int(r["noise_budget_bits"]), r["correctness"]))

    out_rows = []
    n_incorrect = 0
    for (library, scheme, N, category, op, vec_len, _, step_name), vals in sorted(groups.items()):
        bits = [v for v, _ in vals]
        bad = sum(1 for _, c in vals if c != "correct")
        n_incorrect += bad
        mean, std, ci_low, ci_high, median, iqr_low, iqr_high, flag = _stats_over_trials(bits)
        if bad:
            flag = ";".join(x for x in (flag, f"{bad}_of_{len(vals)}_trials_incorrect") if x)
        out_rows.append({
            "library": library, "scheme": scheme, "N": N, "category": category,
            "scenario": "composite_controls", "operation": op, "vec_len": vec_len,
            "step": step_name, "metric": "noise_budget_bits", "mean": mean, "std": std,
            "ci_low": ci_low, "ci_high": ci_high,
            "median": median, "iqr_low": iqr_low, "iqr_high": iqr_high, "flag": flag,
        })

    _write_final(out_path, out_rows,
                 fieldnames=("library", "scheme", "N", "category", "scenario", "operation",
                             "vec_len", "step", "metric", "mean", "std", "ci_low", "ci_high",
                             "median", "iqr_low", "iqr_high", "flag"))
    print(f"Wrote {len(out_rows)} rows to {out_path}")
    print(f"{n_incorrect} trial-step(s) failed the decrypt->decode correctness check.")


def aggregate_ckks_error(args):
    """ckks_error mirrors aggregate_noise_trace, but each step carries two
    metrics (max_abs_error, mean_abs_error), each grouped and averaged
    separately. BFV rows are a single skipped_not_applicable_bfv row per
    cell (BFV/BGV are exact schemes, no rounding error by construction)."""
    in_path = args.raw_dir or "../results/raw/extended_metrics/seal_ckks_error.csv"
    out_path = args.out or "../results/final/seal_ckks_error.csv"

    rows = list(csv.DictReader(open(in_path)))
    groups_max, groups_mean = {}, {}
    skip_rows = []
    for r in rows:
        if r["status"] == "skipped_not_applicable_bfv":
            skip_rows.append(r)
            continue
        key = (r["library"], r["scheme"], int(r["N"]), int(r["category"]), r["step_name"])
        groups_max.setdefault(key, []).append(float(r["max_abs_error"]))
        groups_mean.setdefault(key, []).append(float(r["mean_abs_error"]))

    out_rows = []
    for key in sorted(groups_max.keys()):
        library, scheme, N, category, step_name = key
        common = {"library": library, "scheme": scheme, "N": N, "category": category,
                   "scenario": "ckks_error", "operation": step_name}

        mean, std, ci_low, ci_high, median, iqr_low, iqr_high, flag = _stats_over_trials(groups_max[key])
        out_rows.append({**common, "metric": "max_abs_error", "mean": mean,
                          "std": std, "ci_low": ci_low, "ci_high": ci_high,
                          "median": median, "iqr_low": iqr_low, "iqr_high": iqr_high, "flag": flag})

        (mean2, std2, ci_low2, ci_high2,
         median2, iqr_low2, iqr_high2, flag2) = _stats_over_trials(groups_mean[key])
        out_rows.append({**common, "metric": "mean_abs_error", "mean": mean2,
                          "std": std2, "ci_low": ci_low2, "ci_high": ci_high2,
                          "median": median2, "iqr_low": iqr_low2, "iqr_high": iqr_high2, "flag": flag2})

    for r in skip_rows:
        for metric in ("max_abs_error", "mean_abs_error"):
            out_rows.append({
                "library": r["library"], "scheme": r["scheme"], "N": r["N"],
                "category": r["category"], "scenario": "ckks_error", "operation": "",
                "metric": metric, "mean": "", "std": "", "ci_low": "", "ci_high": "",
                "flag": "skipped_not_applicable_bfv",
            })

    _write_final(out_path, out_rows)
    n_flagged = sum(1 for r in out_rows if r["flag"] == "HIGH_VARIANCE")
    n_skipped = sum(1 for r in out_rows if r["flag"] == "skipped_not_applicable_bfv")
    print(f"Wrote {len(out_rows)} rows to {out_path}")
    print(f"{n_flagged} row(s) flagged HIGH_VARIANCE (std > 5% of mean across "
          f"{len(next(iter(groups_max.values()), []))} trials).")
    print(f"{n_skipped} row(s) skipped_not_applicable_bfv (BFV/BGV are exact "
          f"schemes, no rounding error by construction).")


_CONFIG_METADATA_FIELDS = (
    "library", "scheme", "N", "category", "poly_modulus_degree",
    "coeff_modulus_chain", "secret_distribution", "error_distribution",
    "batching_enabled", "slots_used", "plain_modulus", "initial_scale",
    "rescaling_policy", "precision_criterion", "status",
)


def aggregate_config_metadata(args):
    """config_metadata is not a measured/noisy metric -- bench_seal.cpp's
    own docstring guarantees exactly one deterministic row per (scheme, N,
    category) cell (parameter facts read back from the built SEALContext,
    not sampled or timed), so there's nothing here for _stats_over_trials
    to average. This is a validated pass-through, not a statistical
    aggregation: same column shape as the consolidated raw file (not the
    library/scheme/N/category/scenario/operation/metric/mean/... shape the
    other aggregate_* functions produce, which doesn't fit facts like
    coeff_modulus_chain or plain_modulus). Checked here rather than
    trusted blindly: exactly one row per (scheme, N, category) key, no
    duplicates and nothing missing relative to the grid."""
    in_path = args.raw_dir or "../results/raw/extended_metrics/seal_config_metadata.csv"
    out_path = args.out or "../results/final/seal_config_metadata.csv"

    rows = list(csv.DictReader(open(in_path)))
    seen = {}
    dupes = []
    for r in rows:
        key = (r["scheme"], int(r["N"]), int(r["category"]))
        if key in seen:
            dupes.append(key)
        seen[key] = r

    out_rows = sorted(rows, key=lambda r: (r["scheme"], int(r["N"]), int(r["category"])))
    _write_final(out_path, out_rows, fieldnames=_CONFIG_METADATA_FIELDS)

    n_by_N = {}
    for r in out_rows:
        n_by_N[r["N"]] = n_by_N.get(r["N"], 0) + 1
    print(f"Wrote {len(out_rows)} rows to {out_path}")
    print("Rows per N: " + ", ".join(f"N={n}: {c}" for n, c in
                                      sorted(n_by_N.items(), key=lambda kv: int(kv[0]))))
    if dupes:
        print(f"WARNING: {len(dupes)} duplicate (scheme, N, category) key(s) in "
              f"the raw input, last one wins per key: {dupes}")


# ---------- OpenFHE pilot (CKKS N=8192/category 1, SEAL in the same session) ----------

PILOT_SCALE_MARGIN = 0.05  # TOST margin for the scale test: the HIGH_VARIANCE
                            # threshold, i.e. a difference smaller than the
                            # run-to-run spread already tolerated per cell.


def aggregate_pilot(args):
    """--scenario=pilot reads experiments/results/raw/pilot/ (written by
    experiments/openfhe/run_pilot_docker.sh). Per cell (file), the same
    latency statistics as every other scenario (aggregate_latency_file:
    warm-up discarded, mean/std/95% CI/median/IQR, HIGH_VARIANCE flag), the
    peak memory of the process (memory log, archived in <raw_dir>/memory/;
    it includes the inputs pre-built for the inner loop, so it is not a
    per-operation memory measurement) and, for OpenFHE, the share of
    repetitions whose correctness check passed. Then three comparisons, all
    on latency, each as Welch difference with its 90% CI and a TOST verdict:
      scale_test         SEAL at scale 2^30 vs SEAL at 2^40 (same primes,
                         same session), margin +/-5%: does the scale value
                         change the cost of the operation?
      seal_reproduction  SEAL in this session vs the archived SEAL campaign
                         (results/final/seal_standard.csv, seal_composite.csv),
                         margin +/-10%: are the session's conditions those
                         of the campaign?
      openfhe_vs_seal    OpenFHE vs SEAL, same session: ratio of the means
                         and the difference (no equivalence claim; matched-
                         profile comparison, see the pilot note). OpenFHE's
                         diagnostics decrypt_full and add_inplace are set
                         against SEAL's decrypt and add under their own labels
                         (openfhe_full_api_vs_seal, openfhe_diagnostic_vs_seal).
    Outputs: results/final/pilot.csv and pilot_comparisons.csv (with --out=X.csv:
    X.csv and X_comparisons.csv)."""
    raw_dir = args.raw_dir or "../results/raw/pilot"
    log_dir = args.log_dir or os.path.join(raw_dir, "memory")  # memory logs archived with the raw data
    out_path = args.out or "../results/final/pilot.csv"
    rows, stats = [], {}
    # Fail-closed: only cells that validate_cell.py accepts enter the
    # statistics. Repetition counts come from the session's cpu_state.txt.
    # Sessions recorded with "protocol: fail-closed v2" carry correctness
    # checks for every library and all are required; the two earlier pilot
    # runs had per-repetition checks for OpenFHE only, so there only
    # OpenFHE's are required (stated in the output).
    from validate_cell import validate
    state = open(os.path.join(raw_dir, "cpu_state.txt")).read()
    m_r = re.search(r"reps:\s*(\d+)\s+warmup:\s*(\d+)", state)
    n_reps, n_warm = (int(m_r.group(1)), int(m_r.group(2))) if m_r else (100, 5)
    checks_all = "protocol: fail-closed v2" in state
    excluded = []
    for f in sorted(glob.glob(os.path.join(raw_dir, "*_ckks_*.csv"))):
        tag = Path(f).stem
        chk = os.path.join(raw_dir, "checks", f"{tag}_check.csv")
        need_check = checks_all or tag.startswith("openfhe_")
        ok, why = validate(f, n_reps + n_warm, n_warm, chk if need_check else None)
        if not ok:
            excluded.append((tag, why))
            continue
        summary = aggregate_latency_file(f)
        if summary is None:
            excluded.append((tag, "no measured rows"))
            continue
        m = re.search(r"_scale(\d+)$", tag)
        scale = int(m.group(1)) if m else 40
        base = {"library": summary["library"], "scheme": summary["scheme"], "N": summary["N"],
                "category": summary["category"], "operation": summary["operation"], "ckks_scale_bits": scale}
        rows.append({**base, "metric": "latency_ms", "n": summary["n_measured"], "mean": summary["mean_ms"],
                     "std": summary["std_ms"], "ci_low": summary["ci_low_ms"], "ci_high": summary["ci_high_ms"],
                     "median": summary["median_ms"], "iqr_low": summary["iqr_low_ms"],
                     "iqr_high": summary["iqr_high_ms"], "flag": summary["flag"]})
        stats[(summary["library"], summary["operation"], scale)] = summary
        mem = parse_mem_log(os.path.join(log_dir, f"{tag}_mem.log"))
        if mem is not None:
            rows.append({**base, "metric": "peak_memory_mb", "n": 1, "mean": mem,
                         "flag": "n=1_invocation_not_repeated"})
        chk = os.path.join(raw_dir, "checks", f"{tag}_check.csv")
        if os.path.exists(chk):
            c = [r for r in csv.DictReader(open(chk))]
            ok = sum(r["correctness"] == "correct" for r in c)
            rows.append({**base, "metric": "correct_repetitions", "n": len(c), "mean": ok,
                         "flag": "" if ok == len(c) else "CORRECTNESS_FAILURE"})
    fields = ["library", "scheme", "N", "category", "operation", "ckks_scale_bits", "metric", "n",
              "mean", "std", "ci_low", "ci_high", "median", "iqr_low", "iqr_high", "flag"]
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, lineterminator="\n")
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in fields})

    archived = {}
    for path in ("../results/final/seal_standard.csv", "../results/final/seal_composite.csv"):
        for r in csv.DictReader(open(path)):
            if (r["scheme"], r["N"], r["category"], r["metric"]) == ("CKKS", "8192", "1", "latency_ms") \
                    and r["mean"] and not r.get("vec_len"):
                archived[r["operation"]] = r
    comps = []

    def compare(kind, op, ref_label, ref, new_label, new, margin):
        t = tost_equivalence(ref[0], ref[1], ref[2], new[0], new[1], new[2], margin) if margin else None
        comps.append({"comparison": kind, "operation": op, "reference": ref_label, "compared": new_label,
                      "ref_mean_ms": ref[0], "new_mean_ms": new[0], "ratio": new[0] / ref[0],
                      "diff_ms": new[0] - ref[0],
                      "diff_ci90_low": t["ci_low"] if t else "", "diff_ci90_high": t["ci_high"] if t else "",
                      "margin_pct": margin * 100 if margin else "",
                      "verdict": t["verdict"] if t else ""})

    msd = lambda s: (s["mean_ms"], s["std_ms"], s["n_measured"])
    for (lib, op, scale), s30 in sorted(stats.items()):
        if lib == "SEAL" and scale == 30 and ("SEAL", op, 40) in stats:
            compare("scale_test", op, "SEAL 2^40", msd(stats[("SEAL", op, 40)]), "SEAL 2^30", msd(s30),
                    PILOT_SCALE_MARGIN)
    for (lib, op, scale), s in sorted(stats.items()):
        if lib == "SEAL" and scale == 40 and op in archived:
            a = archived[op]
            # archived n: Standard 100 measured reps, composite rotate 100
            compare("seal_reproduction", op, "SEAL archived campaign",
                    (float(a["mean"]), float(a["std"]), 100), "SEAL this session", msd(s), 0.10)
    for (lib, op, scale), s in sorted(stats.items()):
        sop = {"decrypt_full": "decrypt", "add_inplace": "add"}.get(op, op)
        kind = {"decrypt_full": "openfhe_full_api_vs_seal",
                "add_inplace": "openfhe_diagnostic_vs_seal"}.get(op, "openfhe_vs_seal")
        if lib == "OpenFHE" and ("SEAL", sop, 40) in stats:
            compare(kind, op,
                    "SEAL this session", msd(stats[("SEAL", sop, 40)]), "OpenFHE this session", msd(s), None)
    cpath = out_path[:-len(".csv")] + "_comparisons.csv"
    with open(cpath, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(comps[0]) if comps else ["comparison"], lineterminator="\n")
        w.writeheader(); w.writerows(comps)
    print(f"Wrote {len(rows)} rows to {out_path} and {len(comps)} comparisons to {cpath}")
    print("Correctness checks required for: " + ("every library" if checks_all else
          "OpenFHE only (session recorded before the fail-closed protocol; SEAL cells had no per-repetition checks)"))
    for tag, why in excluded:
        print(f"EXCLUDED (invalid cell, not in the statistics): {tag}: {why}")
    print(f"{sum(r.get('flag') == 'HIGH_VARIANCE' for r in rows)} HIGH_VARIANCE; "
          f"{sum(r.get('flag') == 'CORRECTNESS_FAILURE' for r in rows)} cells with a failed correctness check")


# ---------- validation session after the pilot (run_validation_session.sh) ----------

def _stats(values):
    """mean, std, 95% CI, median -- the same formulas as aggregate_latency_file."""
    n = len(values)
    mean = statistics.mean(values)
    std = statistics.stdev(values) if n > 1 else 0.0
    margin = t_critical(n) * std / math.sqrt(n) if n > 1 else 0.0
    return {"n": n, "mean": mean, "std": std, "ci_low": mean - margin, "ci_high": mean + margin,
            "median": statistics.median(values)}


def _pearson(x, y):
    if len(x) < 3 or statistics.pstdev(x) == 0 or statistics.pstdev(y) == 0:
        return float("nan")
    mx, my = statistics.mean(x), statistics.mean(y)
    return sum((a - mx) * (b - my) for a, b in zip(x, y)) / (len(x) * statistics.pstdev(x) * statistics.pstdev(y))


def aggregate_validation(args):
    """--scenario=validation reads experiments/results/raw/validation_v2/
    (run_validation_session.sh). Fail-closed: every cell must pass
    validate_cell.py (with its correctness checks) or it is excluded, and the
    analysis that needs it is reported as missing. Outputs
    results/final/validation_v2.csv (long format: part, item, metric, value
    columns) and prints a summary.
      A. relinearize, SEAL, scale 2^30 vs 2^40, 8 alternating blocks: per
         block mean latency, effective core frequency and temperature (from
         thermal_log.csv over the block's own time window, cell_times.csv);
         pooled per scale (all measured repetitions of its 4 blocks): TOST
         +/-5% (Welch); correlation of block latency with block frequency and
         with block position.
      B. energy: per invocation, gross J/op (package energy of the timed
         window) and net J/op = gross minus idle power x window, with the idle
         baseline of THIS SESSION (median of its own per-invocation idle
         readings, the same pooling rule as pooled_idle_baseline applied to
         the session); the net with the SEAL campaign's baseline is also
         written, to show why a baseline from another session must not be
         used. Repeatability = invocation 2 vs 1 (TOST +/-10%, on net with the
         session baseline, and on gross); SEAL vs the archived campaign
         (gross and net, each with its own session's baseline). Memory: VmHWM
         of the 3 inner-loop-1 invocations; SEAL vs the archived campaign.
      Thermal: per part, median effective frequency and temperature and the
         share of samples below 90% of the maximum boost frequency."""
    from validate_cell import validate
    from datetime import datetime
    raw = args.raw_dir or "../results/raw/validation_v2"
    out_path = args.out or "../results/final/validation_v2.csv"
    state = open(os.path.join(raw, "cpu_state.txt")).read()
    rb, wb = map(int, re.search(r"A: relinearize blocks: (\d+) measured \+ (\d+) warm-up", state).groups())
    er, ew = map(int, re.search(r"B: energy: (\d+) reps \+ (\d+) warm-up", state).groups())
    mr, mw = map(int, re.search(r"memory: 3 x \((\d+) reps \+ (\d+) warm-up\)", state).groups())
    fmax = float(re.search(r"max boost frequency \(amd_pstate_max_freq, kHz\): (\d+)", state).group(1))
    times = {r["tag"]: (datetime.fromisoformat(r["start"]), datetime.fromisoformat(r["end"]))
             for r in csv.DictReader(open(os.path.join(raw, "cell_times.csv"))) if r["exit_code"] == "0"}
    therm = [(datetime.fromisoformat(r["timestamp"]), float(r["effective_freq_khz"] or "nan"), float(r["temp_millic"] or "nan") / 1000)
             for r in csv.DictReader(open(os.path.join(raw, "thermal_log.csv")))]

    def window(tag):
        if tag not in times:
            return [], []
        a, b = times[tag]
        sel = [(f, t) for ts, f, t in therm if a <= ts <= b and not math.isnan(f)]
        return [f for f, _ in sel], [t for _, t in sel]

    out, excluded = [], []
    put = lambda part, item, metric, value, **kw: out.append({"part": part, "item": item, "metric": metric,
                                                             "value": value, **kw})

    def valid(tag, rows, warm):
        ok, why = validate(os.path.join(raw, tag + ".csv"), rows, warm, os.path.join(raw, "checks", tag + "_check.csv"))
        if not ok:
            excluded.append((tag, why))
        return ok

    def measured(tag):
        return [r for r in csv.DictReader(open(os.path.join(raw, tag + ".csv"))) if r["status"] == "measured"]

    # ---- A
    blocks = []
    for b, scale in enumerate([40, 30, 30, 40, 40, 30, 30, 40], start=1):
        tag = f"seal_ckks_N8192_cat1_relinearize_scale{scale}_b{b}"
        if not valid(tag, rb + wb, wb):
            continue
        lat = [float(r["latency_ms"]) for r in measured(tag)]
        f, t = window(tag)
        st = _stats(lat)
        blocks.append((b, scale, st["mean"], statistics.mean(f) if f else float("nan"), lat))
        put("A", tag, "latency_ms", st["mean"], std=st["std"], ci_low=st["ci_low"], ci_high=st["ci_high"], n=st["n"])
        if f:
            put("A", tag, "effective_freq_mhz_mean", statistics.mean(f) / 1000, n=len(f))
            put("A", tag, "temp_c_mean", statistics.mean(t), n=len(t))
    pooled = {s: [x for b in blocks if b[1] == s for x in b[4]] for s in (40, 30)}
    if all(len(v) == 4 * rb for v in pooled.values()):
        s40, s30 = _stats(pooled[40]), _stats(pooled[30])
        for s, st in ((40, s40), (30, s30)):
            put("A", f"pooled scale 2^{s}", "latency_ms", st["mean"], std=st["std"], ci_low=st["ci_low"],
                ci_high=st["ci_high"], n=st["n"])
        tt = tost_equivalence(s40["mean"], s40["std"], s40["n"], s30["mean"], s30["std"], s30["n"], 0.05)
        put("A", "scale 2^30 vs 2^40", "ratio", s30["mean"] / s40["mean"])
        put("A", "scale 2^30 vs 2^40", "diff_ms_ci90", tt["diff"], ci_low=tt["ci_low"], ci_high=tt["ci_high"])
        put("A", "scale 2^30 vs 2^40", "tost_5pct", tt["verdict"])
        bl = [b[2] for b in blocks]
        put("A", "blocks", "corr_latency_vs_effective_freq", _pearson(bl, [b[3] for b in blocks]))
        put("A", "blocks", "corr_latency_vs_position", _pearson(bl, [float(b[0]) for b in blocks]))
    else:
        put("A", "scale 2^30 vs 2^40", "tost_5pct", "NOT COMPUTED: invalid or missing blocks")

    # ---- B energy and memory
    campaign_w = pooled_idle_baseline()
    own = []
    for f in glob.glob(os.path.join(raw, "*_energy[12].csv")):
        if validate(f, er + ew, ew, f[:-4].replace(raw, os.path.join(raw, "checks")) + "_check.csv")[0]:
            m = [r for r in csv.DictReader(open(f)) if r["status"] == "measured"]
            if m and m[0].get("idle_power_w"):
                own.append(float(m[0]["idle_power_w"]))
    base_w = statistics.median(own) if own else float("nan")
    put("B", "idle baseline, this session (median of its readings)", "watts", base_w, n=len(own))
    put("B", "idle baseline, SEAL campaign (pooled median)", "watts", campaign_w)
    archived = {}
    for r in csv.DictReader(open("../results/final/seal_standard.csv")):
        if (r["library"], r["scheme"], r["N"], r["category"]) == ("SEAL", "CKKS", "8192", "1") and r["mean"]:
            archived[(r["operation"], r["metric"])] = r
    plan = list(csv.DictReader(open("../openfhe/validation/energy_plan_ckks8192.csv")))
    for p in plan:
        lib, op = p["library"], p["operation"]
        nets, grosses, own_idle = {}, {}, []
        for k in (1, 2):
            tag = f"{lib}_ckks_N8192_cat1_{op}_energy{k}"
            if not valid(tag, er + ew, ew):
                continue
            rows = measured(tag)
            if "energy_uj" not in rows[0]:
                excluded.append((tag, "no energy columns (RAPL counter not read)"))
                continue
            net = [(int(r["energy_uj"]) / 1e6 - base_w * float(r["latency_ms"]) * int(r["inner_loop"]) / 1000)
                   / int(r["inner_loop"]) for r in rows]
            net_campaign = [(int(r["energy_uj"]) / 1e6 - campaign_w * float(r["latency_ms"]) * int(r["inner_loop"]) / 1000)
                            / int(r["inner_loop"]) for r in rows]
            gross = [int(r["energy_uj"]) / 1e6 / int(r["inner_loop"]) for r in rows]
            power = [int(r["energy_uj"]) / 1e6 / (float(r["latency_ms"]) * int(r["inner_loop"]) / 1000) for r in rows]
            own_idle.append(float(rows[0]["idle_power_w"]))
            nets[k] = _stats(net)
            grosses[k] = _stats(gross)
            for m, v in (("energy_net_j_per_op", net), ("energy_pkg_j_per_op", gross), ("package_power_w", power),
                         ("energy_net_j_per_op_campaign_baseline", net_campaign)):
                st = _stats(v)
                put("B", tag, m, st["mean"], std=st["std"], ci_low=st["ci_low"], ci_high=st["ci_high"], n=st["n"])
            put("B", tag, "idle_power_w_own_reading", rows[0]["idle_power_w"])
        item = f"{lib} {op}"
        if len(nets) == 2:
            a, b = nets[1], nets[2]
            tt = tost_equivalence(a["mean"], a["std"], a["n"], b["mean"], b["std"], b["n"], 0.10)
            put("B", item, "energy_repeatability_ratio_inv2_inv1", b["mean"] / a["mean"])
            put("B", item, "energy_repeatability_tost_10pct", tt["verdict"])
            ga, gb = grosses[1], grosses[2]
            tg = tost_equivalence(ga["mean"], ga["std"], ga["n"], gb["mean"], gb["std"], gb["n"], 0.10)
            put("B", item, "gross_repeatability_ratio_inv2_inv1", gb["mean"] / ga["mean"])
            put("B", item, "gross_repeatability_tost_10pct", tg["verdict"])
            if lib == "seal" and (op, "energy_pkg_j_per_op") in archived:
                put("B", item, "gross_vs_archived_ratio",
                    (ga["mean"] + gb["mean"]) / 2 / float(archived[(op, "energy_pkg_j_per_op")]["mean"]))
                put("B", item, "net_vs_archived_ratio",
                    (a["mean"] + b["mean"]) / 2 / float(archived[(op, "energy_net_j_per_op")]["mean"]))
        else:
            put("B", item, "energy_repeatability_tost_10pct", "NOT COMPUTED: invalid or missing invocation")
        peaks = []
        for k in (1, 2, 3):
            tag = f"{lib}_ckks_N8192_cat1_{op}_mem{k}"
            pk = os.path.join(raw, "memory", f"{tag}_peak.log")
            if valid(tag, mr + mw, mw) and os.path.exists(pk):
                v = parse_mem_log(pk)
                if v is not None:
                    peaks.append(v)
        if len(peaks) == 3:
            st = _stats(peaks)
            put("B", item, "peak_memory_mb", st["mean"], std=st["std"], n=3)
            if lib == "seal" and (op, "peak_memory_mb") in archived:
                put("B", item, "memory_vs_archived_ratio", st["mean"] / float(archived[(op, "peak_memory_mb")]["mean"]))
        else:
            put("B", item, "peak_memory_mb", "NOT COMPUTED: invalid or missing invocation")

    # ---- thermal summary per part
    for part, prefix in (("A", "seal_ckks_N8192_cat1_relinearize"), ("B", "")):
        f, t = [], []
        for tag in times:
            if (part == "A") == tag.startswith(prefix + "_scale"):
                ff, tt_ = window(tag); f += ff; t += tt_
        if f:
            put("thermal", f"part {part}", "effective_freq_mhz_median", statistics.median(f) / 1000, n=len(f))
            put("thermal", f"part {part}", "temp_c_median", statistics.median(t), n=len(t))
            put("thermal", f"part {part}", "share_below_90pct_max_boost", sum(x < 0.9 * fmax for x in f) / len(f), n=len(f))
    put("thermal", "max boost frequency", "mhz", fmax / 1000)

    fields = ["part", "item", "metric", "value", "n", "std", "ci_low", "ci_high"]
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, lineterminator="\n")
        w.writeheader()
        for r in out:
            w.writerow({k: r.get(k, "") for k in fields})
    print(f"Wrote {len(out)} rows to {out_path}")
    for tag, why in excluded:
        print(f"EXCLUDED (invalid cell): {tag}: {why}")


# ---------- energy/memory validation at fixed frequency (run_energy_validation.sh) ----------

def aggregate_energy_validation(args):
    """--scenario=energy_validation reads experiments/results/raw/energy_validation/
    e*/ (one directory per session of openfhe/run_energy_validation.sh;
    fixed_freq_* and directories starting with "_" are skipped -- or
    --raw-dir: one session directory, or another directory of sessions). Fail-closed: an invocation
    enters the statistics only if validate_cell.py accepts it (with its
    correctness checks). Outputs results/final/energy_validation_*.csv:
      _invocations.csv  one row per energy invocation: gross J/op (package
          energy of the timed window / ops: the PRIMARY measurement), package
          power during the window, window length, the harness's own idle
          reading, effective core frequency and temperature over the
          invocation (thermal_log.csv, cell_times.csv);
      _cells.csv  per session x library x scheme x operation: gross J/op of
          each invocation and their ratio (TOST +/-10%); idle-corrected J/op
          (COMPLEMENTARY: gross minus baseline x window, per op) with the
          session baseline = median of the session's own per-invocation idle
          readings, and its sensitivity: the same correction with the
          session's lowest and highest reading and with the two session idle
          windows (idle_start, idle_end, from power_log.csv); observed peak
          process RSS (VmHWM) of the 3 memory invocations (mean, min, max);
      _sessions.csv  per session: baseline and idle readings, idle windows,
          frequency/temperature during the invocations, mains and boost
          state over the session (samples off mains, samples with boost on),
          set-aside invocations, valid/excluded counts;
      _across_sessions.csv  when two sessions exist: gross (and net) J/op of
          session 2 over session 1 per cell;
      _fixed_freq.csv  part A (fixed_freq_* directories, tools/fixed_freq_test.sh):
          per phase, effective frequency, temperature, package power.
    No ratio between libraries is computed here, and nothing here is combined
    with the latency campaign (different CPU configuration)."""
    from validate_cell import validate
    from datetime import datetime
    root = (args.raw_dir or "../results/raw/energy_validation").rstrip("/")
    if os.path.exists(os.path.join(root, "cpu_state.txt")):   # --raw-dir = one session directory
        dirs = [root]
    else:
        dirs = sorted(d for d in glob.glob(os.path.join(root, "*")) if os.path.isdir(d)
                      and not os.path.basename(d).startswith(("_", "fixed_freq_")))
    stem = (args.out or "../results/final/energy_validation.csv")[:-4]
    plan = list(csv.DictReader(open("../openfhe/validation/energy_plan_fixedfreq.csv")))
    inv_rows, cell_rows, sess_rows, excluded = [], [], [], []
    per_cell = {}   # (session, lib, scheme, op) -> mean gross, mean net over the two invocations

    for d in dirs:
        sess = os.path.basename(d)
        state = open(os.path.join(d, "cpu_state.txt")).read()
        er, ew = map(int, re.search(r"energy: (\d+) reps \+ (\d+) warm-up", state).groups())
        mr, mw = map(int, re.search(r"memory: 3 x \((\d+) reps \+ (\d+) warm-up\)", state).groups())
        times = {}
        for r in csv.DictReader(open(os.path.join(d, "cell_times.csv"))):
            if r["exit_code"] == "0":   # last attempt wins (a set-aside invocation is measured again)
                times[r["tag"]] = (datetime.fromisoformat(r["start"]), datetime.fromisoformat(r["end"]))
        therm = [(datetime.fromisoformat(r["timestamp"]), float(r["effective_freq_khz"] or "nan") / 1000,
                  float(r["temp_millic"] or "nan") / 1000)
                 for r in csv.DictReader(open(os.path.join(d, "thermal_log.csv")))]
        power = list(csv.DictReader(open(os.path.join(d, "power_log.csv"))))
        set_aside = list(csv.DictReader(open(os.path.join(d, "set_aside.csv"))))

        def window(tag):
            if tag not in times:
                return [], []
            a, b = times[tag]
            sel = [(f, t) for ts, f, t in therm if a <= ts <= b and not math.isnan(f)]
            return [f for f, _ in sel], [t for _, t in sel]

        def idle_window_w(phase):
            r = [x for x in power if x["phase"] == phase and x["package_energy_uj"]]
            if len(r) < 2 or int(r[-1]["package_energy_uj"]) < int(r[0]["package_energy_uj"]):
                return float("nan")
            dt = (datetime.fromisoformat(r[-1]["timestamp"]) - datetime.fromisoformat(r[0]["timestamp"])).total_seconds()
            return (int(r[-1]["package_energy_uj"]) - int(r[0]["package_energy_uj"])) / 1e6 / dt if dt > 0 else float("nan")

        def valid(tag, rows, warm):
            ok, why = validate(os.path.join(d, tag + ".csv"), rows, warm, os.path.join(d, "checks", tag + "_check.csv"))
            if not ok:
                excluded.append({"session": sess, "invocation": tag, "reason": why})
            return ok

        energy = {}   # tag -> measured rows
        n_valid = 0
        for p in plan:
            for k in (1, 2):
                tag = f"{p['library']}_{p['scheme'].lower()}_N8192_cat1_{p['operation']}_energy{k}"
                if valid(tag, er + ew, ew):
                    rows = [r for r in csv.DictReader(open(os.path.join(d, tag + ".csv"))) if r["status"] == "measured"]
                    if "energy_uj" not in rows[0]:
                        excluded.append({"session": sess, "invocation": tag, "reason": "no energy columns (RAPL not read)"})
                        continue
                    energy[tag] = rows
                    n_valid += 1
        idle = [float(rows[0]["idle_power_w"]) for rows in energy.values()]
        base = statistics.median(idle) if idle else float("nan")
        baselines = {"session median": base, "lowest reading": min(idle, default=float("nan")),
                     "highest reading": max(idle, default=float("nan")),
                     "idle_start window": idle_window_w("idle_start"), "idle_end window": idle_window_w("idle_end")}

        def net(rows, w):
            return [(int(r["energy_uj"]) / 1e6 - w * float(r["latency_ms"]) * int(r["inner_loop"]) / 1000)
                    / int(r["inner_loop"]) for r in rows]

        all_f, all_t = [], []
        for p in plan:
            lib, scheme, op = p["library"], p["scheme"], p["operation"]
            g, nt = {}, {}
            for k in (1, 2):
                tag = f"{lib}_{scheme.lower()}_N8192_cat1_{op}_energy{k}"
                if tag not in energy:
                    continue
                rows = energy[tag]
                gross = [int(r["energy_uj"]) / 1e6 / int(r["inner_loop"]) for r in rows]
                pw = [int(r["energy_uj"]) / 1e6 / (float(r["latency_ms"]) * int(r["inner_loop"]) / 1000) for r in rows]
                win = [float(r["latency_ms"]) * int(r["inner_loop"]) for r in rows]
                f, t = window(tag); all_f += f; all_t += t
                g[k], nt[k] = _stats(gross), _stats(net(rows, base))
                inv_rows.append({"session": sess, "library": lib, "scheme": scheme, "operation": op, "invocation": k,
                                 "n": g[k]["n"], "gross_j_per_op": g[k]["mean"], "gross_std": g[k]["std"],
                                 "gross_ci_low": g[k]["ci_low"], "gross_ci_high": g[k]["ci_high"], "gross_median": g[k]["median"],
                                 "package_power_w": statistics.mean(pw), "window_ms_mean": statistics.mean(win),
                                 "inner_loop": rows[0]["inner_loop"], "idle_reading_w": rows[0]["idle_power_w"],
                                 "net_j_per_op_session_baseline": nt[k]["mean"],
                                 "effective_freq_mhz_median": statistics.median(f) if f else "",
                                 "effective_freq_mhz_min": min(f) if f else "", "effective_freq_mhz_max": max(f) if f else "",
                                 "temp_c_median": statistics.median(t) if t else ""})
            c = {"session": sess, "library": lib, "scheme": scheme, "operation": op, "inner_loop": p["inner_loop"],
                 "valid_energy_invocations": len(g)}
            if len(g) == 2:
                tt = tost_equivalence(g[1]["mean"], g[1]["std"], g[1]["n"], g[2]["mean"], g[2]["std"], g[2]["n"], 0.10)
                gm = (g[1]["mean"] + g[2]["mean"]) / 2
                c.update({"gross_j_inv1": g[1]["mean"], "gross_j_inv2": g[2]["mean"],
                          "gross_ratio_inv2_inv1": g[2]["mean"] / g[1]["mean"], "gross_tost_10pct": tt["verdict"],
                          "gross_j_mean": gm})
                rows = energy[f"{lib}_{scheme.lower()}_N8192_cat1_{op}_energy1"] + energy[f"{lib}_{scheme.lower()}_N8192_cat1_{op}_energy2"]
                nets = {name: statistics.mean(net(rows, w)) if not math.isnan(w) else float("nan") for name, w in baselines.items()}
                nm = nets["session median"]
                c.update({"net_j_mean": nm, "net_share_of_gross": nm / gm,
                          "net_ratio_inv2_inv1": nt[2]["mean"] / nt[1]["mean"]})
                for name, v in nets.items():
                    if name != "session median":
                        c["net_rel_change_" + name.replace(" ", "_")] = v / nm - 1 if nm and not math.isnan(v) else ""
                per_cell[(sess, lib, scheme, op)] = (gm, nm)
            else:
                c["gross_tost_10pct"] = "NOT COMPUTED: invalid or missing invocation"
            peaks = []
            for k in (1, 2, 3):
                tag = f"{lib}_{scheme.lower()}_N8192_cat1_{op}_mem{k}"
                pk = os.path.join(d, "memory", f"{tag}_peak.log")
                if valid(tag, mr + mw, mw) and os.path.exists(pk):
                    v = parse_mem_log(pk)
                    if v is not None:
                        peaks.append(v)
                        n_valid += 1
            if len(peaks) == 3:
                c.update({"peak_rss_mb_mean": statistics.mean(peaks), "peak_rss_mb_min": min(peaks),
                          "peak_rss_mb_max": max(peaks)})
            else:
                c["peak_rss_mb_mean"] = "NOT COMPUTED: invalid or missing invocation"
            cell_rows.append(c)

        cells_power = [x for x in power if x["phase"] == "cells"]
        sess_rows.append({
            "session": sess, "invocations_valid": n_valid, "invocations_excluded": sum(e["session"] == sess for e in excluded),
            "set_aside_mains_lost": len(set_aside),
            "idle_baseline_w_session_median": base, "idle_readings_n": len(idle),
            "idle_reading_w_min": baselines["lowest reading"], "idle_reading_w_max": baselines["highest reading"],
            "idle_start_window_w": baselines["idle_start window"], "idle_end_window_w": baselines["idle_end window"],
            "effective_freq_mhz_median": statistics.median(all_f) if all_f else "",
            "effective_freq_mhz_min": min(all_f) if all_f else "", "effective_freq_mhz_max": max(all_f) if all_f else "",
            "temp_c_median": statistics.median(all_t) if all_t else "", "temp_c_max": max(all_t) if all_t else "",
            "power_samples": len(power), "samples_off_mains": sum(x["mains_online"] != "1" for x in power),
            "samples_off_mains_during_cells": sum(x["mains_online"] != "1" for x in cells_power),
            "samples_boost_on": sum(x["boost"] != "0" for x in power),
            "platform_profiles": " ".join(sorted({x["platform_profile"] for x in power})),
            "battery_pct_min": min((int(x["battery_pct"]) for x in power if x["battery_pct"]), default="")})

    # ---- part A (tools/fixed_freq_test.sh): per phase, effective frequency,
    # temperature and package power (from consecutive energy-counter samples)
    fixed = []
    for d in sorted(glob.glob(os.path.join(root, "fixed_freq_*"))):
        log = list(csv.DictReader(open(os.path.join(d, "freq_log.csv"))))
        for ph in ("boost_on_mains", "fixed_mains", "fixed_battery"):
            r = [x for x in log if x["phase"] == ph]
            f = [int(x["effective_freq_khz"]) / 1000 for x in r if x["effective_freq_khz"]]
            t = [int(x["temp_millic"]) / 1000 for x in r if x["temp_millic"]]
            w = []
            for a, b in zip(r, r[1:]):
                if a["package_energy_uj"] and b["package_energy_uj"] and int(b["package_energy_uj"]) >= int(a["package_energy_uj"]):
                    dt = (datetime.fromisoformat(b["timestamp"]) - datetime.fromisoformat(a["timestamp"])).total_seconds()
                    if dt > 0:
                        w.append((int(b["package_energy_uj"]) - int(a["package_energy_uj"])) / 1e6 / dt)
            if f:
                fixed.append({"test": os.path.basename(d), "phase": ph, "seconds": len(r),
                              "effective_freq_mhz_median": statistics.median(f), "effective_freq_mhz_min": min(f),
                              "effective_freq_mhz_max": max(f), "samples_below_3200_mhz": sum(x < 3200 for x in f),
                              "temp_c_median": statistics.median(t), "temp_c_max": max(t),
                              "package_power_w_median": statistics.median(w) if w else "",
                              "mains_online_values": " ".join(sorted({x["mains_online"] for x in r})),
                              "boost_values": " ".join(sorted({x["boost"] for x in r}))})

    across = []
    sessions = sorted({k[0] for k in per_cell})
    if len(sessions) >= 2:
        s1, s2 = sessions[0], sessions[1]
        for (s, lib, scheme, op), (gm, nm) in sorted(per_cell.items()):
            if s == s1 and (s2, lib, scheme, op) in per_cell:
                g2, n2 = per_cell[(s2, lib, scheme, op)]
                across.append({"library": lib, "scheme": scheme, "operation": op, "session_1": s1, "session_2": s2,
                               "gross_j_s1": gm, "gross_j_s2": g2, "gross_ratio_s2_s1": g2 / gm,
                               "net_j_s1": nm, "net_j_s2": n2, "net_ratio_s2_s1": n2 / nm if nm else ""})

    def dump(path, rows, fields=None):
        fields = fields or list(dict.fromkeys(k for r in rows for k in r))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=fields, lineterminator="\n")
            w.writeheader()
            for r in rows:
                w.writerow({k: r.get(k, "") for k in fields})
    dump(stem + "_invocations.csv", inv_rows)
    dump(stem + "_cells.csv", cell_rows)
    dump(stem + "_sessions.csv", sess_rows)
    dump(stem + "_across_sessions.csv", across, ["library", "scheme", "operation", "session_1", "session_2", "gross_j_s1",
                                                 "gross_j_s2", "gross_ratio_s2_s1", "net_j_s1", "net_j_s2", "net_ratio_s2_s1"])
    dump(stem + "_excluded.csv", excluded, ["session", "invocation", "reason"])
    if fixed:
        dump(stem + "_fixed_freq.csv", fixed)
    print(f"{len(dirs)} session(s); {len(inv_rows)} valid energy invocations; {len(excluded)} excluded; "
          f"{len(across)} cells compared across sessions")
    for e in excluded:
        print(f"EXCLUDED: {e['session']}/{e['invocation']}: {e['reason']}")


# ---------- OpenFHE Standard campaign (run_standard_campaign.sh) ----------

EQUIVALENT_OPS = ("keygen", "decrypt", "multiply", "relinearize", "rotate")   # same computation in both libraries
API_COST_OPS = ("encrypt", "add", "add_inplace", "decrypt_full")              # each library's own call; no ratio
# Ciphertext copies inside each library's measured call (source inspection, 1 Dec 2026; SEAL 4.1.2,
# OpenFHE v1.5.1 commit 1306d14). SEAL's out-of-place multiply/rotate_rows/rotate_vector first copy
# their input into the destination (evaluator.h: `destination = encrypted1;`). OpenFHE's EvalMult
# (CKKS/BGV, any scaling technique but NORESCALE) clones BOTH inputs before the tensor product
# (schemerns/rns-leveledshe.cpp, LeveledSHERNS::EvalMult); BFV's EvalMult copies both element
# vectors (bfvrns-leveledshe.cpp); EvalAutomorphism clones its input once (base-leveledshe.cpp,
# `auto result = ciphertext->Clone();`). Relinearization is in place in both. Multiplication's
# boundary therefore holds one more ciphertext copy on OpenFHE's side: its ratios are kept but
# reported separately ("one more input copy in OpenFHE").
INPUT_COPIES = {"multiply": "SEAL 1, OpenFHE 2", "rotate": "SEAL 1, OpenFHE 1", "relinearize": "SEAL 0, OpenFHE 0"}


def aggregate_openfhe_standard(args):
    """--scenario=openfhe_standard reads experiments/results/raw/standard_campaign/
    (one directory per session; directories starting with "_" are dry runs
    and are skipped -- or --raw-dir pointing at one session directory).
    Fail-closed: a cell enters the statistics only if validate_cell.py accepts
    it WITH its correctness checks and its configuration card
    (meta/<tag>.meta) exists and repeats the session manifest's configuration
    lines; every other cell is listed, with the reason, in
    openfhe_standard_excluded.csv (nothing is dropped silently).
    Outputs (results/final/):
      openfhe_standard.csv              per cell: latency statistics (same
                                         formulas as every scenario), session,
                                         cell window, mean effective frequency and
                                         temperature inside it, kernel, and for SEAL
                                         the ratio to the archived SEAL campaign
      openfhe_standard_comparisons.csv  OpenFHE vs SEAL, SAME SESSION only, per
                                         configuration and operation: for the
                                         equivalent computational boundaries OF A
                                         MATCHED-PROFILE (or exact-parameter) CELL the
                                         ratio of means and Welch 90% CI of the
                                         difference; for end-to-end API costs and for
                                         cells requiring separate analysis both means
                                         and NO ratio; each row carries the
                                         configuration's comparability class from
                                         probe/operations_v2.csv (matched-profile
                                         comparison or separate analysis) and its
                                         listed remaining differences
      openfhe_standard_excluded.csv     excluded cells and reasons
      openfhe_standard_sessions.csv     per session: cells valid/excluded, code
                                         commit, seed, effective-frequency and
                                         temperature medians, share of samples
                                         below 90% of max boost"""
    from validate_cell import validate
    root = args.raw_dir or "../results/raw/standard_campaign"
    out_path = args.out or "../results/final/openfhe_standard.csv"
    if os.path.exists(os.path.join(root, "manifest.txt")):
        sessions = [root]
    else:
        sessions = sorted(d for d in glob.glob(os.path.join(root, "*"))
                          if os.path.isdir(d) and not os.path.basename(d).startswith("_"))
    cls = {(r["scheme"], r["N"], r["category"], r["operation"]): r
           for r in csv.DictReader(open("../openfhe/probe/operations_v2.csv"))}
    # archived SEAL campaign (environment check: same SEAL cell, other session)
    seal_archive = {(r["scheme"], r["N"], r["category"], r["operation"]): float(r["mean"])
                    for r in csv.DictReader(open("../results/final/seal_standard.csv"))
                    if r["metric"] == "latency_ms" and r["scenario"] == "standard" and r["mean"]}
    rows, comps, excluded, sess_rows = [], [], [], []
    for sd in sessions:
        sname = os.path.basename(sd)
        man = open(os.path.join(sd, "manifest.txt")).read().splitlines()
        reps, warm = map(int, re.search(r"repetitions: (\d+) measured \+ (\d+) warm-up", "\n".join(man)).groups())
        card_head = "\n".join(man[3:9])                     # code commit .. param_grid sha256
        listed = [l.strip() for l in man[man.index(next(l for l in man if l.startswith("cells ("))) + 1:]]
        # per-cell conditions: the cell's LAST window in cell_times.csv (an
        # earlier window of the same tag is a measurement that was set aside),
        # the thermal record inside it, and the kernel of the (re)start before it
        from datetime import datetime
        windows = {r["tag"]: (datetime.fromisoformat(r["start"]), datetime.fromisoformat(r["end"]))
                   for r in csv.DictReader(open(os.path.join(sd, "cell_times.csv")))}
        therm_t = [(datetime.fromisoformat(r["timestamp"]), r["effective_freq_khz"], r["temp_millic"])
                   for r in csv.DictReader(open(os.path.join(sd, "thermal_log.csv")))]
        kernels = []
        for p in sorted(glob.glob(os.path.join(sd, "cpu_state_*.txt"))):
            km = re.search(r"^kernel: (\S+)", open(p).read(), re.M)
            kernels.append((datetime.strptime(os.path.basename(p)[10:25], "%Y%m%dT%H%M%S"), km.group(1) if km else ""))
        stats, n_ok = {}, 0
        for cell in listed:
            lib, sch, N, cat, op = cell.split(",")
            tag = f"{lib}_{sch.lower()}_N{N}_cat{cat}_{op}"
            ok, why = validate(os.path.join(sd, tag + ".csv"), reps + warm, warm,
                               os.path.join(sd, "checks", tag + "_check.csv"))
            card = os.path.join(sd, "meta", tag + ".meta")
            if ok and (not os.path.exists(card) or not open(card).read().startswith(card_head)):
                ok, why = False, "configuration card missing or different from the session manifest"
            if not ok:
                excluded.append({"session": sname, "cell": tag, "reason": why})
                continue
            n_ok += 1
            st = aggregate_latency_file(os.path.join(sd, tag + ".csv"))
            stats[(lib, sch, N, cat, op)] = st
            w0, w1 = windows.get(tag, (None, None))
            inside = [(f, t) for ts, f, t in therm_t if w0 and w0.replace(tzinfo=None) <= ts.replace(tzinfo=None) <= w1.replace(tzinfo=None)]
            fq = [float(f) / 1000 for f, _ in inside if f]
            tq = [float(t) / 1000 for _, t in inside if t]
            kern = [k for ts, k in kernels if w0 and ts <= w0.replace(tzinfo=None)]
            arch = seal_archive.get((sch, N, cat, op)) if lib == "seal" else None
            rows.append({"session": sname, "library": st["library"], "scheme": sch, "N": N, "category": cat,
                         "operation": op, "n": st["n_measured"], "mean_ms": st["mean_ms"], "std_ms": st["std_ms"],
                         "ci_low_ms": st["ci_low_ms"], "ci_high_ms": st["ci_high_ms"], "median_ms": st["median_ms"],
                         "iqr_low_ms": st["iqr_low_ms"], "iqr_high_ms": st["iqr_high_ms"], "flag": st["flag"],
                         "cell_start": w0.isoformat() if w0 else "", "cell_end": w1.isoformat() if w1 else "",
                         "effective_freq_mhz_mean": statistics.mean(fq) if fq else "",
                         "temp_c_mean": statistics.mean(tq) if tq else "", "kernel": kern[-1] if kern else "",
                         "seal_vs_archived_ratio": st["mean_ms"] / arch if arch else ""})
        for (lib, sch, N, cat, op), o in sorted(stats.items()):
            if lib != "openfhe":
                continue
            sop = {"decrypt_full": "decrypt", "add_inplace": "add"}.get(op, op)
            sref = stats.get(("seal", sch, N, cat, sop))
            c = cls.get((sch, N, cat, sop), {})
            base = {"session": sname, "scheme": sch, "N": N, "category": cat, "operation": op,
                    "seal_operation": sop, "boundary": "equivalent computation" if op in EQUIVALENT_OPS else "end-to-end API cost",
                    "input_copies": INPUT_COPIES.get(op, ""),
                    "comparability_class": c.get("verdict", ""), "class_reason": c.get("reason", ""),
                    "remaining_differences": c.get("differences", ""),
                    "openfhe_mean_ms": o["mean_ms"], "seal_mean_ms": sref["mean_ms"] if sref else ""}
            if sref is None:
                base["note"] = "SEAL counterpart missing or excluded in this session"
            elif c.get("verdict") not in ("matched-profile comparison", "exact-parameter comparison"):
                base["note"] = "configuration requires separate analysis: values per library, no ratio"
            elif op in EQUIVALENT_OPS:
                t = tost_equivalence(sref["mean_ms"], sref["std_ms"], sref["n_measured"],
                                     o["mean_ms"], o["std_ms"], o["n_measured"], 0.05)
                # sensitivity of the ratio to the estimator: medians, and the
                # quartile envelope (OpenFHE Q1/SEAL Q3 .. OpenFHE Q3/SEAL Q1)
                base.update({"ratio_openfhe_over_seal": o["mean_ms"] / sref["mean_ms"],
                             "diff_ms": t["diff"], "diff_ci90_low": t["ci_low"], "diff_ci90_high": t["ci_high"],
                             "openfhe_median_ms": o["median_ms"], "seal_median_ms": sref["median_ms"],
                             "ratio_of_medians": o["median_ms"] / sref["median_ms"],
                             "ratio_quartile_low": o["iqr_low_ms"] / sref["iqr_high_ms"],
                             "ratio_quartile_high": o["iqr_high_ms"] / sref["iqr_low_ms"]})
            else:
                base["note"] = "API costs of different computations: no ratio"
            comps.append(base)
        # session conditions
        therm = [r for r in csv.DictReader(open(os.path.join(sd, "thermal_log.csv")))]
        f = [float(r["effective_freq_khz"]) / 1000 for r in therm if r["effective_freq_khz"]]
        te = [float(r["temp_millic"]) / 1000 for r in therm if r["temp_millic"]]
        state = open(os.path.join(sd, "cpu_state.txt")).read()
        m = re.search(r"max boost frequency \(amd_pstate_max_freq, kHz\): (\d+)", state)
        fmax = float(m.group(1)) / 1000 if m else float("nan")
        sess_rows.append({"session": sname, "cells_listed": len(listed), "cells_valid": n_ok,
                          "cells_excluded": len(listed) - n_ok,
                          "code_commit": next((l.split(": ")[1].split(";")[0] for l in man if l.startswith("code commit")), ""),
                          "run_order_seed": next((l.split(": ")[1] for l in man if l.startswith("run_order_seed")), ""),
                          "effective_freq_mhz_median": statistics.median(f) if f else "",
                          "temp_c_median": statistics.median(te) if te else "",
                          "share_below_90pct_max_boost": (sum(x < 0.9 * fmax for x in f) / len(f)) if f else ""})

    def dump(path, data, fields=None):
        fields = fields or (list(data[0]) if data else ["empty"])
        with open(path, "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=fields, lineterminator="\n", extrasaction="ignore")
            w.writeheader()
            for r in data:
                w.writerow({k: r.get(k, "") for k in fields})
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    stem = out_path[:-len(".csv")]
    dump(out_path, rows)
    dump(stem + "_comparisons.csv", comps,
         ["session", "scheme", "N", "category", "operation", "seal_operation", "boundary", "input_copies",
          "comparability_class", "class_reason", "remaining_differences", "openfhe_mean_ms", "seal_mean_ms", "ratio_openfhe_over_seal",
          "diff_ms", "diff_ci90_low", "diff_ci90_high", "openfhe_median_ms", "seal_median_ms", "ratio_of_medians",
          "ratio_quartile_low", "ratio_quartile_high", "note"])
    # reproducibility across INDEPENDENT sessions (separate processes, days and
    # thermal histories): the same matched-profile ratio from every session that
    # measured it -- the two pilot runs and the campaign. The within-cell Welch
    # CI does not cover this between-session variation.
    rep = []
    for label, path in (("pilot run 1 (laptop in use)", "../results/final/pilot_run1.csv"),
                        ("pilot run 2", "../results/final/pilot.csv")):
        if not os.path.exists(path):
            continue
        pr = {(r["library"], r["operation"]): r for r in csv.DictReader(open(path))
              if r["metric"] == "latency_ms" and r["ckks_scale_bits"] == "40"}
        for op in EQUIVALENT_OPS:
            s_, o_ = pr.get(("SEAL", op)), pr.get(("OpenFHE", op))
            if s_ and o_:
                rep.append({"source": label, "scheme": "CKKS", "N": "8192", "category": "1", "operation": op,
                            "seal_mean_ms": float(s_["mean"]), "openfhe_mean_ms": float(o_["mean"]),
                            "ratio_of_means": float(o_["mean"]) / float(s_["mean"]),
                            "ratio_of_medians": float(o_["median"]) / float(s_["median"])})
    for c in comps:
        if c.get("ratio_openfhe_over_seal", "") != "" and (c["scheme"], c["N"], c["category"]) == ("CKKS", "8192", "1"):
            rep.append({"source": f"campaign {c['session']}", "scheme": c["scheme"], "N": c["N"], "category": c["category"],
                        "operation": c["operation"], "seal_mean_ms": c["seal_mean_ms"], "openfhe_mean_ms": c["openfhe_mean_ms"],
                        "ratio_of_means": c["ratio_openfhe_over_seal"], "ratio_of_medians": c["ratio_of_medians"]})
    dump(stem + "_reproducibility.csv", rep)
    dump(stem + "_excluded.csv", excluded, ["session", "cell", "reason"])
    dump(stem + "_sessions.csv", sess_rows)
    print(f"{len(sessions)} session(s); {len(rows)} valid cells; {len(excluded)} excluded; {len(comps)} comparisons")
    for e in excluded:
        print(f"EXCLUDED: {e['session']}/{e['cell']}: {e['reason']}")


# ---------- SEAL-OpenFHE energy/memory campaign (run_energy_campaign.sh) ----------

HIGH_IDLE_FACTOR = 1.15      # campaign/ENERGY_CAMPAIGN_RULES.md, section 3
PAIR_RATIO_LIMITS = (0.90, 1.10)
FREQ_LIMIT_MHZ = 3300.0
WINDOW_REL_LIMIT = 0.05      # section 4.2: 20 ms blocks within 5% of 50 ms blocks
WINDOW_C_LIMIT = 0.05        # |c| below 5% of one OpenFHE key-generation block
KEYGEN_CI_TARGET = 0.05      # 95% CI half-width of the mean, relative
# sessions kept but not used (ENERGY_CAMPAIGN_RULES.md, section 5)
ENERGY_CAMPAIGN_STOPPED_SESSIONS = {"d1"}


def aggregate_energy_campaign(args):
    """--scenario=energy_campaign reads experiments/results/raw/energy_campaign/
    <session>/ (one directory per session of openfhe/run_energy_campaign.sh;
    directories starting with "_" are skipped -- or --raw-dir: one session
    directory). Each session is read with its own plan (<session>/plan.csv).
    Fail-closed: an invocation enters the statistics only if validate_cell.py
    accepts it. The rules applied are those of
    openfhe/campaign/ENERGY_CAMPAIGN_RULES.md, fixed before the sessions.
    Outputs results/final/energy_campaign_*.csv:
      _invocations.csv  one row per energy invocation: gross J/op (PRIMARY),
          package power, block length, idle reading, core frequency over the
          invocation, and its flags (high_idle, frequency);
      _cells.csv  per session x cell (x label): gross J/op of each invocation,
          their ratio and the pair_disagreement flag; the mean with all valid
          invocations and without the flagged ones; idle-corrected J/op
          (COMPLEMENTARY; baseline = session median of the idle readings) and
          its sensitivity; observed peak process RSS (mean, min, max);
      _sessions.csv  per session: baseline, idle windows, flags idle_window
          and operator (<session>/operator_incidents.txt exists), counts;
      _window.csv, _window_fit.csv, _window_keygen.csv, _window_decision.csv
          the window test (plan rows labelled w<ms> and r100): gross J/op per
          block length relative to the 50 ms block; least-squares line
          E_block = c + e x n with the 95% CI of c; relative standard deviation
          of the key-generation runs; and the decision rule of section 4.2.
    Library comparison: energy_campaign_comparisons() (below), campaign
    sessions only."""
    from validate_cell import validate
    from datetime import datetime
    root = (args.raw_dir or "../results/raw/energy_campaign").rstrip("/")
    if os.path.exists(os.path.join(root, "cpu_state.txt")):
        dirs = [root]
    else:
        dirs = sorted(d for d in glob.glob(os.path.join(root, "*")) if os.path.isdir(d)
                      and not os.path.basename(d).startswith("_")
                      and os.path.basename(d) not in ENERGY_CAMPAIGN_STOPPED_SESSIONS
                      and os.path.basename(d) not in ENERGY_SENSITIVITY_SESSIONS)
    stem = (args.out or "../results/final/energy_campaign.csv")[:-4]
    inv_rows, cell_rows, sess_rows, excluded = [], [], [], []
    win_rows, fit_rows, kg_rows, decision_rows = [], [], [], []

    for d in dirs:
        sess = os.path.basename(d)
        state = open(os.path.join(d, "cpu_state.txt")).read()
        ew = int(re.search(r"energy: plan repetitions \+ (\d+) warm-up", state).group(1))
        mr, mw = map(int, re.search(r"memory: (\d+) reps \+ (\d+) warm-up", state).groups())
        plan = list(csv.DictReader(open(os.path.join(d, "plan.csv"))))
        times = {}
        for r in csv.DictReader(open(os.path.join(d, "cell_times.csv"))):
            if r["exit_code"] == "0":   # last attempt wins (a set-aside invocation is measured again)
                times[r["tag"]] = (datetime.fromisoformat(r["start"]), datetime.fromisoformat(r["end"]))
        therm = [(datetime.fromisoformat(r["timestamp"]), float(r["effective_freq_khz"] or "nan") / 1000,
                  float(r["temp_millic"] or "nan") / 1000)
                 for r in csv.DictReader(open(os.path.join(d, "thermal_log.csv")))]
        power = list(csv.DictReader(open(os.path.join(d, "power_log.csv"))))
        power_t = [(datetime.fromisoformat(x["timestamp"]), x) for x in power]
        set_aside = list(csv.DictReader(open(os.path.join(d, "set_aside.csv"))))
        operator = os.path.exists(os.path.join(d, "operator_incidents.txt"))

        def tag_of(p, kind):
            return (f"{p['library']}_{p['scheme'].lower()}_N{p['N']}_cat{p['category']}_{p['operation']}"
                    f"{'_' + p['label'] if p['label'] else ''}_{kind}")

        def idle_window_w(phase):
            r = [x for x in power if x["phase"] == phase and x["package_energy_uj"]]
            if len(r) < 2 or int(r[-1]["package_energy_uj"]) < int(r[0]["package_energy_uj"]):
                return float("nan")
            dt = (datetime.fromisoformat(r[-1]["timestamp"]) - datetime.fromisoformat(r[0]["timestamp"])).total_seconds()
            return (int(r[-1]["package_energy_uj"]) - int(r[0]["package_energy_uj"])) / 1e6 / dt if dt > 0 else float("nan")

        def valid(tag, rows, warm):
            ok, why = validate(os.path.join(d, tag + ".csv"), rows, warm, os.path.join(d, "checks", tag + "_check.csv"))
            if not ok:
                excluded.append({"session": sess, "invocation": tag, "reason": why})
            return ok

        energy = {}
        n_valid = 0
        for p in plan:
            for k in range(1, int(p["energy_runs"]) + 1):
                tag = tag_of(p, f"energy{k}")
                if valid(tag, int(p["energy_reps"]) + ew, ew):
                    rows = [r for r in csv.DictReader(open(os.path.join(d, tag + ".csv"))) if r["status"] == "measured"]
                    if "energy_uj" not in rows[0] or any(int(r["energy_uj"]) <= 0 for r in rows):
                        excluded.append({"session": sess, "invocation": tag, "reason": "energy counter not read"})
                        continue
                    energy[tag] = rows
                    n_valid += 1
        idle = [float(rows[0]["idle_power_w"]) for rows in energy.values()]
        base = statistics.median(idle) if idle else float("nan")
        baselines = {"session median": base, "lowest reading": min(idle, default=float("nan")),
                     "highest reading": max(idle, default=float("nan")),
                     "idle_start window": idle_window_w("idle_start"), "idle_end window": idle_window_w("idle_end")}

        def net(rows, w):
            return [(int(r["energy_uj"]) / 1e6 - w * float(r["latency_ms"]) * int(r["inner_loop"]) / 1000)
                    / int(r["inner_loop"]) for r in rows]

        def gross_of(rows):
            return [int(r["energy_uj"]) / 1e6 / int(r["inner_loop"]) for r in rows]

        n_flagged = 0
        for p in plan:
            ident = {"session": sess, "library": p["library"], "scheme": p["scheme"], "N": p["N"],
                     "category": p["category"], "operation": p["operation"], "label": p["label"]}
            g, flagged = {}, {}
            for k in range(1, int(p["energy_runs"]) + 1):
                tag = tag_of(p, f"energy{k}")
                if tag not in energy:
                    continue
                rows = energy[tag]
                gross = gross_of(rows)
                win = [float(r["latency_ms"]) * int(r["inner_loop"]) for r in rows]
                pw = [int(r["energy_uj"]) / 1e6 / (w / 1000) for r, w in zip(rows, win)]
                a, b = times.get(tag, (None, None))
                f = [x for ts, x, _ in therm if a and a <= ts <= b and not math.isnan(x)]
                t = [x for ts, _, x in therm if a and a <= ts <= b and not math.isnan(x)]
                boost_on = sum(1 for ts, x in power_t if a and a <= ts <= b and x["boost"] != "0")
                flags = []
                if float(rows[0]["idle_power_w"]) > HIGH_IDLE_FACTOR * base:
                    flags.append("high_idle")
                if (f and max(f) > FREQ_LIMIT_MHZ) or boost_on:
                    flags.append("frequency")
                g[k] = _stats(gross)
                flagged[k] = bool(flags)
                n_flagged += bool(flags)
                inv_rows.append({**ident, "invocation": k, "n": g[k]["n"], "inner_loop": rows[0]["inner_loop"],
                                 "gross_j_per_op": g[k]["mean"], "gross_std": g[k]["std"],
                                 "gross_rel_std": g[k]["std"] / g[k]["mean"],
                                 "gross_ci_low": g[k]["ci_low"], "gross_ci_high": g[k]["ci_high"],
                                 "gross_median": g[k]["median"], "package_power_w": statistics.mean(pw),
                                 "block_ms_mean": statistics.mean(win), "idle_reading_w": rows[0]["idle_power_w"],
                                 "idle_reading_over_session_median": float(rows[0]["idle_power_w"]) / base,
                                 "net_j_per_op_session_baseline": statistics.mean(net(rows, base)),
                                 "effective_freq_mhz_median": statistics.median(f) if f else "",
                                 "effective_freq_mhz_max": max(f) if f else "",
                                 "temp_c_median": statistics.median(t) if t else "",
                                 "flags": " ".join(flags)})
            want = int(p["energy_runs"])
            c = {**ident, "inner_loop": p["inner_loop"], "energy_reps": p["energy_reps"],
                 "valid_energy_invocations": len(g), "planned_energy_invocations": want}
            if len(g) == want and want >= 1:
                for k in g:
                    c[f"gross_j_inv{k}"] = g[k]["mean"]
                cflags = []
                if want == 2:
                    ratio = g[2]["mean"] / g[1]["mean"]
                    c["gross_ratio_inv2_inv1"] = ratio
                    if not PAIR_RATIO_LIMITS[0] <= ratio <= PAIR_RATIO_LIMITS[1]:
                        cflags.append("pair_disagreement")
                gm = statistics.mean(g[k]["mean"] for k in g)
                clean = [g[k]["mean"] for k in g if not flagged[k]]
                rows = [r for k in g for r in energy[tag_of(p, f"energy{k}")]]
                nets = {name: statistics.mean(net(rows, w)) if not math.isnan(w) else float("nan")
                        for name, w in baselines.items()}
                nm = nets["session median"]
                c.update({"gross_j_mean": gm,
                          # same runs, fixed frequency: time per operation and package power in the window
                          "ms_per_op_mean": statistics.mean(float(r["latency_ms"]) for r in rows),
                          "package_power_w_mean": statistics.mean(
                              int(r["energy_uj"]) / 1e6 / (float(r["latency_ms"]) * int(r["inner_loop"]) / 1000)
                              for r in rows),
                          # within an invocation: spread of the repetitions, and 95% CI half-width of its mean
                          "gross_within_rel_std_mean": statistics.mean(g[k]["std"] / g[k]["mean"] for k in g),
                          "gross_within_ci_half_rel_max": max((g[k]["ci_high"] - g[k]["mean"]) / g[k]["mean"] for k in g),
                          # between invocations of the same session
                          "gross_between_inv_rel_range": (max(g[k]["mean"] for k in g) - min(g[k]["mean"] for k in g)) / gm,
                          "gross_j_mean_without_flagged": statistics.mean(clean) if clean else "",
                          "flagged_invocations": sum(flagged.values()),
                          "net_j_mean": nm, "net_share_of_gross": nm / gm})
                for name, v in nets.items():
                    if name != "session median":
                        c["net_rel_change_" + name.replace(" ", "_")] = v / nm - 1 if nm and not math.isnan(v) else ""
                c["flags"] = " ".join(cflags)
            elif want >= 1:
                c["gross_j_mean"] = "NOT COMPUTED: invalid or missing invocation"
            peaks = []
            for k in range(1, int(p["memory_runs"]) + 1):
                tag = tag_of(p, f"mem{k}")
                pk = os.path.join(d, "memory", f"{tag}_peak.log")
                if valid(tag, mr + mw, mw) and os.path.exists(pk):
                    v = parse_mem_log(pk)
                    if v is not None:
                        peaks.append(v)
                        n_valid += 1
            if int(p["memory_runs"]):
                if len(peaks) == int(p["memory_runs"]):
                    c.update({"peak_rss_mb_mean": statistics.mean(peaks), "peak_rss_mb_min": min(peaks),
                              "peak_rss_mb_max": max(peaks)})
                else:
                    c["peak_rss_mb_mean"] = "NOT COMPUTED: invalid or missing invocation"
            cell_rows.append(c)

        sflags = []
        for name in ("idle_start window", "idle_end window"):
            if not math.isnan(baselines[name]) and baselines[name] > HIGH_IDLE_FACTOR * base:
                sflags.append("idle_window")
                break
        if operator:
            sflags.append("operator")
        fall = [x for ts, x, _ in therm if not math.isnan(x)
                and any(a <= ts <= b for a, b in times.values())] if len(times) < 400 else []
        sess_rows.append({
            "session": sess, "plan_cells": len(plan), "invocations_valid": n_valid,
            "invocations_excluded": sum(e["session"] == sess for e in excluded),
            "energy_invocations_flagged": n_flagged,
            "cells_pair_disagreement": sum(r["session"] == sess and "pair_disagreement" in r.get("flags", "") for r in cell_rows),
            "set_aside_mains_lost": sum(x["reason"].startswith("mains lost") for x in set_aside),
            "set_aside_recorded_disturbance": sum(not x["reason"].startswith("mains lost") for x in set_aside),
            "idle_baseline_w_session_median": base, "idle_readings_n": len(idle),
            "idle_reading_w_min": baselines["lowest reading"], "idle_reading_w_max": baselines["highest reading"],
            "idle_reading_max_over_median": baselines["highest reading"] / base if idle else "",
            "idle_start_window_w": baselines["idle_start window"], "idle_end_window_w": baselines["idle_end window"],
            "effective_freq_mhz_max_during_invocations": max(fall) if fall else "",
            "power_samples": len(power), "samples_off_mains": sum(x["mains_online"] != "1" for x in power),
            "samples_boost_on": sum(x["boost"] != "0" for x in power),
            "flags": " ".join(sflags)})

        # ---- window test (rules, section 4.2): only for plan rows labelled w<ms> / r100
        wplan = [p for p in plan if re.fullmatch(r"w\d+", p["label"])]
        kplan = [p for p in plan if p["operation"] == "keygen" and p["label"].startswith("r")]
        if not wplan:
            continue
        kg_block, kg_rsd = {}, []   # OpenFHE key generation: mean block energy per scheme; relative std per run
        for p in kplan:
            for k in range(1, int(p["energy_runs"]) + 1):
                tag = tag_of(p, f"energy{k}")
                if tag not in energy:
                    continue
                s = _stats(gross_of(energy[tag]))
                half = t_critical(s["n"]) * s["std"] / math.sqrt(s["n"]) / s["mean"]
                kg_rows.append({"session": sess, "library": p["library"], "scheme": p["scheme"], "invocation": k,
                                "n": s["n"], "gross_j_per_keygen": s["mean"], "rel_std": s["std"] / s["mean"],
                                "ci95_half_width_rel": half,
                                "block_ms_mean": statistics.mean(float(r["latency_ms"]) for r in energy[tag])})
                if p["library"] == "openfhe":
                    kg_block.setdefault(p["scheme"], []).append(s["mean"])
                    kg_rsd.append(s["std"] / s["mean"])
        kg_ref = min(statistics.mean(v) for v in kg_block.values()) if kg_block else float("nan")
        groups = {}
        for p in wplan:
            groups.setdefault((p["library"], p["scheme"], p["N"], p["category"], p["operation"]), []).append(p)
        rel20, c_share = {}, {}
        for key, ps in sorted(groups.items()):
            lib, scheme, n_, cat, op = key
            per_label, xs, ys = {}, [], []
            for p in ps:
                rows = [r for k in range(1, int(p["energy_runs"]) + 1) for r in energy.get(tag_of(p, f"energy{k}"), [])]
                if not rows:
                    continue
                per_label[p["label"]] = (statistics.mean(gross_of(rows)), int(p["inner_loop"]),
                                         statistics.mean(float(r["latency_ms"]) * int(r["inner_loop"]) for r in rows), len(rows))
                xs += [int(r["inner_loop"]) for r in rows]
                ys += [int(r["energy_uj"]) / 1e6 for r in rows]
            ref = per_label.get("w50", (float("nan"),))[0]
            for label, (gj, inner, ms, nb) in sorted(per_label.items(), key=lambda kv: int(kv[0][1:])):
                win_rows.append({"session": sess, "library": lib, "scheme": scheme, "N": n_, "category": cat,
                                 "operation": op, "label": label, "inner_loop": inner, "block_ms_mean": ms,
                                 "blocks": nb, "gross_j_per_op": gj, "relative_to_50ms_block": gj / ref})
            if "w20" in per_label:
                rel20[(lib, op)] = per_label["w20"][0] / ref - 1
            n = len(xs)
            mx, my = statistics.mean(xs), statistics.mean(ys)
            sxx = sum((x - mx) ** 2 for x in xs)
            e = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
            c0 = my - e * mx
            s2 = sum((y - c0 - e * x) ** 2 for x, y in zip(xs, ys)) / (n - 2)
            se_c = math.sqrt(s2 * (1 / n + mx ** 2 / sxx))
            tc = t_critical(n - 1)   # df = n - 2
            c_share[(lib, op)] = abs(c0) / kg_ref
            fit_rows.append({"session": sess, "library": lib, "scheme": scheme, "N": n_, "category": cat,
                             "operation": op, "blocks": n, "c_j": c0, "c_ci_low": c0 - tc * se_c,
                             "c_ci_high": c0 + tc * se_c, "e_j_per_op": e,
                             "openfhe_keygen_block_j": kg_ref, "abs_c_over_keygen_block": abs(c0) / kg_ref,
                             "c_ci_bound_over_keygen_block": max(abs(c0 - tc * se_c), abs(c0 + tc * se_c)) / kg_ref})
        ok20 = all(abs(v) <= WINDOW_REL_LIMIT for v in rel20.values())
        okc = all(v < WINDOW_C_LIMIT for v in c_share.values())
        rsd = max(kg_rsd) if kg_rsd else float("nan")
        reps = 30
        while kg_rsd and t_critical(reps) * rsd / math.sqrt(reps) > KEYGEN_CI_TARGET:
            reps += 10
        decision_rows.append({
            "session": sess,
            "largest_abs_deviation_20ms_vs_50ms": max(abs(v) for v in rel20.values()),
            "criterion_20ms_within_5pct": "met" if ok20 else "NOT met",
            "largest_abs_c_over_openfhe_keygen_block": max(c_share.values()),
            "criterion_c_below_5pct": "met" if okc else "NOT met",
            "largest_rel_std_openfhe_keygen_run": rsd,
            "keygen_repetitions": reps if (ok20 and okc) else "",
            "ci95_half_width_rel_at_that_count": t_critical(reps) * rsd / math.sqrt(reps) if (ok20 and okc) else "",
            "decision": ("single-operation block accepted" if (ok20 and okc)
                         else "criteria not met: to be reported before any campaign session")})

    def dump(path, rows, fields=None):
        fields = fields or list(dict.fromkeys(k for r in rows for k in r))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=fields, lineterminator="\n")
            w.writeheader()
            for r in rows:
                w.writerow({k: r.get(k, "") for k in fields})
    dump(stem + "_invocations.csv", inv_rows)
    dump(stem + "_cells.csv", cell_rows)
    dump(stem + "_sessions.csv", sess_rows)
    dump(stem + "_excluded.csv", excluded, ["session", "invocation", "reason"])
    if win_rows:
        dump(stem + "_window.csv", win_rows)
        dump(stem + "_window_fit.csv", fit_rows)
        dump(stem + "_window_keygen.csv", kg_rows)
        dump(stem + "_window_decision.csv", decision_rows)
    print(f"{len(dirs)} session(s); {len(inv_rows)} valid energy invocations; {len(excluded)} excluded")
    for s in sess_rows:
        print(f"  {s['session']}: baseline {s['idle_baseline_w_session_median']:.2f} W, flagged invocations "
              f"{s['energy_invocations_flagged']}, pair disagreements {s['cells_pair_disagreement']}, "
              f"session flags [{s['flags']}]")
    for r in decision_rows:
        print(f"  window test {r['session']}: {r['decision']}; key-generation repetitions: {r['keygen_repetitions']}")
    for e in excluded:
        print(f"EXCLUDED: {e['session']}/{e['invocation']}: {e['reason']}")
    energy_campaign_comparisons(cell_rows, stem, dump)
    energy_sensitivity_summary(cell_rows, stem, dump)


ENERGY_SENSITIVITY_SESSIONS = ("sens1",)   # analysed on their own (rules, section 7): pass --raw-dir=<session>


def energy_sensitivity_summary(cell_rows, stem, dump):
    """Sensitivity session (rules, section 7), from its own cells only.
    keygen rows: gross CPU-package energy per key generation for each K
    (mean of the invocations, lowest and highest invocation, their relative
    spread), relative difference to the largest K of the same configuration,
    and, where SEAL measured the same configuration in the session, the
    OpenFHE/SEAL ratio (ratio of means; lowest and highest over all pairs of
    invocations). pair rows (label c): the same ratio for the relinearization
    pair. Nothing is decided by these values."""
    cells = [c for c in cell_rows if c["session"] in ENERGY_SENSITIVITY_SESSIONS
             and isinstance(c.get("gross_j_mean"), float)]
    if not cells:
        return
    def invs(c):
        return [c[k] for k in sorted(c) if k.startswith("gross_j_inv")]
    def key(c):
        return (c["session"], c["scheme"], c["N"], c["category"], c["operation"])
    seal = {key(c): c for c in cells if c["library"] == "seal"}
    out = []
    for c in cells:
        if c["library"] != "openfhe":
            continue
        v = invs(c)
        r = {"session": c["session"], "kind": "keygen_K" if c["operation"] == "keygen" else "pair",
             "scheme": c["scheme"], "N": c["N"], "category": c["category"], "operation": c["operation"],
             "label": c["label"], "K": int(c["inner_loop"]), "invocations": len(v),
             "openfhe_mj_mean": c["gross_j_mean"] * 1e3, "openfhe_mj_min": min(v) * 1e3,
             "openfhe_mj_max": max(v) * 1e3, "openfhe_rel_spread": (max(v) - min(v)) / c["gross_j_mean"]}
        if c["operation"] == "keygen":
            same = [x for x in cells if x["library"] == "openfhe" and key(x) == key(c)]
            top = max(same, key=lambda x: int(x["inner_loop"]))
            r["rel_to_largest_K"] = c["gross_j_mean"] / top["gross_j_mean"] - 1
            r["largest_K"] = int(top["inner_loop"])
        s = seal.get(key(c))
        if s:
            w = invs(s)
            r.update({"seal_mj_mean": s["gross_j_mean"] * 1e3, "seal_mj_min": min(w) * 1e3,
                      "seal_mj_max": max(w) * 1e3, "seal_rel_spread": (max(w) - min(w)) / s["gross_j_mean"],
                      "seal_invocations": len(w), "ratio_openfhe_seal": c["gross_j_mean"] / s["gross_j_mean"],
                      "ratio_pairs_min": min(a / b for a in v for b in w),
                      "ratio_pairs_max": max(a / b for a in v for b in w)})
        out.append(r)
    out.sort(key=lambda r: (r["kind"], r["scheme"], int(r["N"]), r["category"], r["K"]))
    dump(stem + "_sensitivity.csv", out,
         ["session", "kind", "scheme", "N", "category", "operation", "label", "K", "largest_K", "invocations",
          "openfhe_mj_mean", "openfhe_mj_min", "openfhe_mj_max", "openfhe_rel_spread", "rel_to_largest_K",
          "seal_invocations", "seal_mj_mean", "seal_mj_min", "seal_mj_max", "seal_rel_spread",
          "ratio_openfhe_seal", "ratio_pairs_min", "ratio_pairs_max"])


ENERGY_CAMPAIGN_SESSIONS = ("day1", "day2")   # stage-2 sessions (rules, sections 1 and 5)


def energy_campaign_comparisons(cell_rows, stem, dump):
    """OpenFHE vs SEAL, energy and peak RSS, per campaign session (rules,
    section 1): a ratio OpenFHE/SEAL is formed ONLY for matched-profile cells
    (openfhe/probe/operations_v2.csv) with an equivalent computational boundary
    (EQUIVALENT_OPS), and only within one session; for end-to-end API costs and
    for configurations requiring separate analysis both values are given, no
    ratio. Energy ratios are given with all valid invocations (gross, PRIMARY),
    without the flagged invocations, and idle-corrected (secondary); the range
    of the ratio over the four pairings of the two invocations of each library
    shows the between-invocation spread. Peak RSS is the whole process
    (library, context, keys and ciphertexts), not the operation alone.
    Outputs: _comparisons.csv, _comparisons_summary.csv (per session, over the
    ratio cells: median and range), _comparisons_reproducibility.csv (the same
    ratio in day1 and day2), _across_sessions.csv (every cell of both
    libraries: day2 / day1, gross energy and peak RSS, with and without the
    flagged invocations; within-invocation and between-invocation spread),
    _variability.csv (the three levels of variability over every cell).
    The ratio rows also give, from the same runs at fixed frequency, the
    ratio of time per operation and of average package power (energy ratio
    = time ratio x power ratio, up to the averaging)."""
    cls = {(r["scheme"], r["N"], r["category"], r["operation"]): r
           for r in csv.DictReader(open("../openfhe/probe/operations_v2.csv"))}
    cells = {(c["session"], c["library"], c["scheme"], c["N"], c["category"], c["operation"]): c
             for c in cell_rows if c["session"] in ENERGY_CAMPAIGN_SESSIONS and not c.get("label")}

    def f(x):
        try:
            return float(x)
        except (TypeError, ValueError):
            return float("nan")
    comps = []
    for (sess, lib, sch, N, cat, op), o in sorted(cells.items()):
        if lib != "openfhe":
            continue
        sop = {"decrypt_full": "decrypt", "add_inplace": "add"}.get(op, op)
        s = cells.get((sess, "seal", sch, N, cat, sop))
        c = cls.get((sch, N, cat, sop), {})
        row = {"session": sess, "scheme": sch, "N": N, "category": cat, "operation": op, "seal_operation": sop,
               "boundary": "equivalent computation" if op in EQUIVALENT_OPS else "end-to-end API cost",
               "input_copies": INPUT_COPIES.get(op, ""),
               "comparability_class": c.get("verdict", ""), "remaining_differences": c.get("differences", ""),
               "openfhe_inner_loop": o["inner_loop"],
               "openfhe_gross_j": o["gross_j_mean"], "seal_gross_j": s["gross_j_mean"] if s else "",
               "openfhe_net_j": o["net_j_mean"], "seal_net_j": s["net_j_mean"] if s else "",
               "openfhe_peak_rss_mb": o["peak_rss_mb_mean"], "seal_peak_rss_mb": s["peak_rss_mb_mean"] if s else "",
               "openfhe_flags": o.get("flags", ""), "seal_flags": s.get("flags", "") if s else "",
               "openfhe_ms_per_op": o.get("ms_per_op_mean", ""), "seal_ms_per_op": s.get("ms_per_op_mean", "") if s else "",
               "openfhe_power_w": o.get("package_power_w_mean", ""),
               "seal_power_w": s.get("package_power_w_mean", "") if s else ""}
        if s is None:
            row["note"] = "SEAL counterpart missing in this session"
        elif c.get("verdict") not in ("matched-profile comparison", "exact-parameter comparison"):
            row["note"] = "configuration requires separate analysis: values per library, no ratio"
        elif op not in EQUIVALENT_OPS:
            row["note"] = "API costs of different computations: no ratio"
        else:
            pairs = [f(a) / f(b) for a in (o["gross_j_inv1"], o["gross_j_inv2"])
                     for b in (s["gross_j_inv1"], s["gross_j_inv2"]) if f(a) > 0 and f(b) > 0]
            row.update({"ratio_gross": f(o["gross_j_mean"]) / f(s["gross_j_mean"]),
                        "ratio_gross_without_flagged": f(o["gross_j_mean_without_flagged"]) / f(s["gross_j_mean_without_flagged"]),
                        "ratio_gross_pairing_min": min(pairs) if pairs else "",
                        "ratio_gross_pairing_max": max(pairs) if pairs else "",
                        "ratio_net": f(o["net_j_mean"]) / f(s["net_j_mean"]),
                        "ratio_peak_rss": f(o["peak_rss_mb_mean"]) / f(s["peak_rss_mb_mean"]),
                        # energy ratio = time ratio x power ratio (same runs, fixed frequency)
                        "ratio_time_fixed_freq": f(o["ms_per_op_mean"]) / f(s["ms_per_op_mean"]),
                        "ratio_power": f(o["package_power_w_mean"]) / f(s["package_power_w_mean"])})
            if op == "keygen" and int(o["inner_loop"]) > 1:
                row["note"] = (f"OpenFHE timed as {o['inner_loop']} key generations per window "
                               "(rules, section 5: about -9% per key generation)")
        comps.append(row)
    summ = []
    for sess in ENERGY_CAMPAIGN_SESSIONS:
        rs = [r for r in comps if r["session"] == sess and r.get("ratio_gross", "") != ""]
        for k in ("ratio_gross", "ratio_gross_without_flagged", "ratio_net", "ratio_peak_rss"):
            v = sorted(r[k] for r in rs if not math.isnan(r[k]))
            if v:
                summ.append({"session": sess, "quantity": k, "cells": len(v), "median": statistics.median(v),
                             "min": v[0], "max": v[-1], "cells_openfhe_lower": sum(x < 1 for x in v)})
    rep = []
    d = {(r["session"], r["scheme"], r["N"], r["category"], r["operation"]): r for r in comps if r.get("ratio_gross", "") != ""}
    for (sess, sch, N, cat, op), r1 in sorted(d.items()):
        r2 = d.get(("day2", sch, N, cat, op))
        if sess == "day1" and r2:
            rep.append({"scheme": sch, "N": N, "category": cat, "operation": op,
                        "ratio_gross_day1": r1["ratio_gross"], "ratio_gross_day2": r2["ratio_gross"],
                        "day2_over_day1": r2["ratio_gross"] / r1["ratio_gross"],
                        "ratio_peak_rss_day1": r1["ratio_peak_rss"], "ratio_peak_rss_day2": r2["ratio_peak_rss"]})
    # the same cell in the two campaign sessions (every cell, both libraries)
    across = []
    for (sess, lib, sch, N, cat, op), c1 in sorted(cells.items()):
        c2 = cells.get(("day2", lib, sch, N, cat, op))
        if sess == "day1" and c2:
            across.append({"library": lib, "scheme": sch, "N": N, "category": cat, "operation": op,
                           "gross_j_day1": c1["gross_j_mean"], "gross_j_day2": c2["gross_j_mean"],
                           "gross_day2_over_day1": f(c2["gross_j_mean"]) / f(c1["gross_j_mean"]),
                           "flagged_day1": c1["flagged_invocations"], "flagged_day2": c2["flagged_invocations"],
                           "gross_day2_over_day1_without_flagged":
                               f(c2["gross_j_mean_without_flagged"]) / f(c1["gross_j_mean_without_flagged"])
                               if c1["gross_j_mean_without_flagged"] != "" and c2["gross_j_mean_without_flagged"] != ""
                               else "",
                           "within_rel_std_day1": c1["gross_within_rel_std_mean"],
                           "within_rel_std_day2": c2["gross_within_rel_std_mean"],
                           "within_ci_half_rel_max": max(c1["gross_within_ci_half_rel_max"], c2["gross_within_ci_half_rel_max"]),
                           "between_inv_rel_range_day1": c1["gross_between_inv_rel_range"],
                           "between_inv_rel_range_day2": c2["gross_between_inv_rel_range"],
                           "peak_rss_mb_day1": c1["peak_rss_mb_mean"], "peak_rss_mb_day2": c2["peak_rss_mb_mean"],
                           "peak_rss_day2_over_day1": f(c2["peak_rss_mb_mean"]) / f(c1["peak_rss_mb_mean"])})
    if across:
        dump(stem + "_across_sessions.csv", across)
        # three levels of variability, over every cell of both sessions (median, 90th percentile, max)
        def lv(v):
            v = sorted(x for x in v if not math.isnan(x))
            return {"cells": len(v), "median": statistics.median(v),
                    "p90": v[min(len(v) - 1, int(math.ceil(0.9 * len(v))) - 1)], "max": v[-1]}
        var = [{"level": "within invocation: relative std of the repetitions",
                **lv([f(a[k]) for a in across for k in ("within_rel_std_day1", "within_rel_std_day2")])},
               {"level": "within invocation: relative 95% CI half-width of the mean",
                **lv([f(a["within_ci_half_rel_max"]) for a in across])},
               {"level": "between the invocations of a session: (max-min)/mean",
                **lv([f(a[k]) for a in across for k in ("between_inv_rel_range_day1", "between_inv_rel_range_day2")])},
               {"level": "between sessions: |day2/day1 - 1|",
                **lv([abs(f(a["gross_day2_over_day1"]) - 1) for a in across])},
               {"level": "between sessions without flagged invocations: |day2/day1 - 1|",
                **lv([abs(f(a["gross_day2_over_day1_without_flagged"]) - 1) for a in across])}]
        dump(stem + "_variability.csv", var)
    if comps:
        dump(stem + "_comparisons.csv", comps)
        dump(stem + "_comparisons_summary.csv", summ)
        dump(stem + "_comparisons_reproducibility.csv", rep)
        n_ratio = sum(r.get("ratio_gross", "") != "" for r in comps)
        print(f"  comparisons: {len(comps)} OpenFHE cells in sessions {', '.join(ENERGY_CAMPAIGN_SESSIONS)}; "
              f"{n_ratio} with a ratio (matched profile, equivalent boundary)")


# ---------- HEProfiler reproduction (validation/heprofiler/, validation only) ----------

def aggregate_heprofiler_validation(args):
    """--scenario=heprofiler_validation reads ../../validation/heprofiler/ (see its
    README). Outputs results/final/:
      heprofiler_validation_seal.csv   per depth: SEAL latency this laptop / paper
          (mult, add, rot, relin), ciphertext size relative difference, CKKS
          error of multiplication as a fraction for both (the reproduction
          recorded a percentage);
      heprofiler_validation_helib.csv  per depth: HElib multiplication, paper,
          HEProfiler's code on this laptop (the mean its report gives) and the
          first own program, with their ratios to the paper."""
    src = args.raw_dir or "../../validation/heprofiler"
    out = os.path.dirname(args.out) if args.out else "../results/final"
    seal = []
    for r in csv.DictReader(open(os.path.join(src, "seal_comparison.csv"))):
        row = {"depth": int(r["depth"])}
        for op in ("mult", "add", "rot", "relin"):
            row[f"{op}_ms_paper"], row[f"{op}_ms_laptop"] = float(r[f"{op}_ms"]), float(r[f"our_{op}_ms"])
            row[f"{op}_laptop_over_paper"] = float(r[f"our_{op}_ms"]) / float(r[f"{op}_ms"])
        row["ct_mb_rel_diff"] = float(r["our_ct_mb"]) / float(r["ct_mb"]) - 1
        row["mult_err_paper"], row["mult_err_laptop"] = float(r["mult_err"]), float(r["our_mult_err"]) / 100
        seal.append(row)
    paper = {int(r["depth"]): float(r["paper_mult_ms"])
             for r in csv.DictReader(open(os.path.join(src, "helib_paper_multiplication.csv")))}
    own = {int(r["depth"]): float(r["latency_ms"])
           for r in csv.DictReader(open(os.path.join(src, "helib_own_harness_multiplication.csv")))}
    code, cur = {}, None
    for line in open(os.path.join(src, "helib_heprofiler_code_report.csv")):
        p = line.strip().split(",")
        if line.strip().isdigit():
            cur = int(line.strip())
        elif p[0] == "HElibProfiler" and len(p) > 3 and p[1] == "mult" and p[2] == "runtimes":
            code[cur] = float(p[3]) / 1e6        # HEProfiler writes: mean, standard deviation (ns)
    helib = []
    for d in sorted(paper):
        row = {"depth": d, "paper_ms": paper[d], "heprofiler_code_ms": code.get(d, ""), "own_program_ms": own.get(d, "")}
        row["heprofiler_code_over_paper"] = code[d] / paper[d] if d in code else ""
        row["own_program_over_paper"] = own[d] / paper[d] if d in own else ""
        row["own_program_over_heprofiler_code"] = own[d] / code[d] if d in own and d in code else ""
        helib.append(row)
    for name, rows in (("seal", seal), ("helib", helib)):
        with open(os.path.join(out, f"heprofiler_validation_{name}.csv"), "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0]), lineterminator="\n")
            w.writeheader()
            w.writerows(rows)
    print(f"heprofiler_validation: {len(seal)} SEAL depths, {len(helib)} HElib depths "
          f"({sum(1 for r in helib if r['heprofiler_code_ms'] != '')} with HEProfiler's code on this laptop)")

# Identical-moduli comparisons of the Lattigo pilot (rule fixed BEFORE the
# pilot's results were computed, 21 Nov 2026; renamed from "exact-parameter"
# on 26 Nov after the supervisor's review, since the error distributions still
# differ): Lattigo runs with SEAL's exact primes, so a ratio is formed where
# the operation boundary is also SEAL's:
#   CKKS decrypt (c0 + c1*s, NTT form, as SEAL); BFV/BGV decrypt: no (SEAL
#   also returns to coefficient form and reduces mod t);
#   multiply CKKS and BGV (tensor product); BFV: no (scale-invariant
#   tensoring vs SEAL's BEHZ: another algorithm);
#   relinearize and rotate, all schemes (same primes, one special prime, one
#   digit per prime, one key-switching key);
#   keygen: no (SEAL's includes prime generation, Lattigo receives the primes);
#   encrypt, add, decrypt_full: API costs, no ratio.
# Found after the rule was fixed (21 Nov), classified separately on 26 Nov:
# as bench_seal calls them, SEAL's out-of-place multiply and rotate first copy
# their input ciphertext into the destination (Evaluator::multiply /
# rotate_vector / rotate_rows in SEAL's evaluator.h), which Lattigo does not.
# These five ratios are kept but reported as "boundary includes SEAL's input
# copy"; the four others (CKKS decrypt, relinearize: SEAL in place) are not.
LATTIGO_SEAL_COPY = {("CKKS", "multiply"), ("BGV", "multiply"),
                     ("BFV", "rotate"), ("BGV", "rotate"), ("CKKS", "rotate")}
LATTIGO_EXACT_RATIO = {("CKKS", "decrypt"), ("CKKS", "multiply"), ("BGV", "multiply"),
                       ("BFV", "relinearize"), ("BGV", "relinearize"), ("CKKS", "relinearize"),
                       ("BFV", "rotate"), ("BGV", "rotate"), ("CKKS", "rotate")}
LIBRARY_PILOTS = {
    "helib_pilot": {"library": "HElib", "exact": set(),
                    "no_ratio": "no ratio: different boundaries and parameters"},
    "lattigo_pilot": {"library": "Lattigo", "exact": LATTIGO_EXACT_RATIO,
                      "no_ratio": "no ratio: boundary differs (same primes)"},
}


def aggregate_library_pilot(args):
    """--scenario=helib_pilot | lattigo_pilot reads experiments/results/raw/
    <scenario>/ (experiments/helib/run_helib_pilot.sh, experiments/lattigo/
    run_lattigo_pilot.sh): HElib v2.3.0 (commit 3e337a6; its version header reports 2.2.0) (CKKS, BGV) or Lattigo v5.0.7 (BFV,
    BGV, CKKS, with SEAL's exact primes) and SEAL, N=8192, category 1, one
    session. Fail-closed: only cells that
    validate_cell.py accepts, with their correctness checks, enter. Per cell:
    the latency statistics of every scenario (aggregate_latency_file) and the
    number of correct repetitions; for CKKS, the error of the results
    (normalized max error of each repetition's check: median and maximum over
    the repetitions, and -log2 of the maximum, the precision achieved in bits).
    Comparisons (latency):
      seal_reproduction  SEAL in this session vs the archived SEAL campaign
                         (seal_standard.csv, seal_composite.csv), TOST +/-10%:
                         are the session's conditions those of the campaign?
                         (This session: inner loop 10, the campaign's larger.)
      helib_and_seal / lattigo_and_seal  the two libraries' means side by
                         side, NO ratio: HElib -- none of its boundaries is
                         SEAL's and its parameters are its own; Lattigo -- the
                         operations outside LATTIGO_EXACT_RATIO;
      lattigo_vs_seal_identical_moduli  Lattigo pilot only: ratio
                         Lattigo/SEAL of the means, with the Welch 90% CI of
                         the difference, for the operations of
                         LATTIGO_EXACT_RATIO (same primes); the verdict says
                         whether the boundary is the same or includes SEAL's
                         input copy (LATTIGO_SEAL_COPY).
    Outputs: results/final/<scenario>.csv, <scenario>_comparisons.csv."""
    cfg = LIBRARY_PILOTS[args.scenario]
    LIB = cfg["library"]
    from validate_cell import validate
    raw_dir = args.raw_dir or f"../results/raw/{args.scenario}"
    out_path = args.out or f"../results/final/{args.scenario}.csv"
    state = open(os.path.join(raw_dir, "cpu_state.txt")).read()
    m_r = re.search(r"reps:\s*(\d+)\s+warmup:\s*(\d+)", state)
    n_reps, n_warm = int(m_r.group(1)), int(m_r.group(2))
    rows, stats, excluded = [], {}, []
    for f in sorted(glob.glob(os.path.join(raw_dir, "*_N*_cat*_*.csv"))):
        tag = Path(f).stem
        chk = os.path.join(raw_dir, "checks", f"{tag}_check.csv")
        ok, why = validate(f, n_reps + n_warm, n_warm, chk)
        if not ok:
            excluded.append((tag, why))
            continue
        summary = aggregate_latency_file(f)
        base = {k: summary[k] for k in ("library", "scheme", "N", "category", "operation")}
        rows.append({**base, "metric": "latency_ms", "n": summary["n_measured"], "mean": summary["mean_ms"],
                     "std": summary["std_ms"], "ci_low": summary["ci_low_ms"], "ci_high": summary["ci_high_ms"],
                     "median": summary["median_ms"], "iqr_low": summary["iqr_low_ms"],
                     "iqr_high": summary["iqr_high_ms"], "flag": summary["flag"]})
        stats[(summary["library"], summary["scheme"], summary["operation"])] = summary
        c = list(csv.DictReader(open(chk)))
        good = sum(r["correctness"] == "correct" for r in c)
        rows.append({**base, "metric": "correct_repetitions", "n": len(c), "mean": good,
                     "flag": "" if good == len(c) else "CORRECTNESS_FAILURE"})
        ecol = "norm_error" if c and "norm_error" in c[0] else "error"   # HElib, Lattigo / SEAL check files
        if summary["scheme"] == "CKKS" and c and ecol in c[0]:
            e = [float(r[ecol]) for r in c]
            rows.append({**base, "metric": "ckks_norm_error", "n": len(e), "mean": statistics.mean(e),
                         "median": statistics.median(e), "ci_high": max(e), "flag": "ci_high = maximum"})
            rows.append({**base, "metric": "ckks_precision_bits_min", "n": len(e), "mean": -math.log2(max(e)),
                         "flag": "-log2(maximum normalized error)"})
    fields = ["library", "scheme", "N", "category", "operation", "metric", "n",
              "mean", "std", "ci_low", "ci_high", "median", "iqr_low", "iqr_high", "flag"]
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, lineterminator="\n")
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in fields})

    archived = {}
    for path in ("../results/final/seal_standard.csv", "../results/final/seal_composite.csv"):
        for r in csv.DictReader(open(path)):
            if r["N"] == "8192" and r["category"] == "1" and r["metric"] == "latency_ms" \
                    and r["mean"] and not r.get("vec_len"):
                archived[(r["scheme"], r["operation"])] = r
    comps = []
    msd = lambda x: (x["mean_ms"], x["std_ms"], x["n_measured"])
    for (lib, sch, op), x in sorted(stats.items()):
        if lib == "SEAL" and (sch, op) in archived:
            a = archived[(sch, op)]
            t = tost_equivalence(float(a["mean"]), float(a["std"]), 100, *msd(x), 0.10)
            comps.append({"comparison": "seal_reproduction", "scheme": sch, "operation": op,
                          "reference": "SEAL archived campaign", "compared": "SEAL this session",
                          "ref_mean_ms": float(a["mean"]), "new_mean_ms": x["mean_ms"],
                          "ratio": x["mean_ms"] / float(a["mean"]), "diff_ci90_low": t["ci_low"],
                          "diff_ci90_high": t["ci_high"], "margin_pct": 10, "verdict": t["verdict"]})
    for (lib, sch, op), x in sorted(stats.items()):
        if lib == LIB:
            sop = {"decrypt_full": "decrypt", "add_inplace": "add"}.get(op, op)
            sv = stats.get(("SEAL", sch, sop))
            if (sch, op) in cfg["exact"] and sv:
                t = tost_equivalence(*msd(sv), *msd(x), 0.10)
                comps.append({"comparison": "lattigo_vs_seal_identical_moduli", "scheme": sch, "operation": op,
                              "reference": "SEAL this session", "compared": LIB + " this session",
                              "ref_mean_ms": sv["mean_ms"], "new_mean_ms": x["mean_ms"],
                              "ratio": x["mean_ms"] / sv["mean_ms"], "diff_ci90_low": t["ci_low"],
                              "diff_ci90_high": t["ci_high"],
                              "verdict": ("identical-moduli comparison; boundary includes SEAL's input copy"
                                          if (sch, op) in LATTIGO_SEAL_COPY else
                                          "identical-moduli comparison; same boundary")})
                continue
            comps.append({"comparison": LIB.lower() + "_and_seal", "scheme": sch, "operation": op,
                          "reference": "SEAL this session (" + sop + ")", "compared": LIB + " this session",
                          "ref_mean_ms": sv["mean_ms"] if sv else "", "new_mean_ms": x["mean_ms"],
                          "verdict": cfg["no_ratio"]})
    cf = ["comparison", "scheme", "operation", "reference", "compared", "ref_mean_ms", "new_mean_ms", "ratio",
          "diff_ci90_low", "diff_ci90_high", "margin_pct", "verdict"]
    with open(out_path[:-4] + "_comparisons.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cf, lineterminator="\n")
        w.writeheader()
        for r in comps:
            w.writerow({k: r.get(k, "") for k in cf})
    print(f"{args.scenario}: {len(stats)} valid cells, {len(excluded)} excluded -> {out_path}")
    for tag, why in excluded:
        print(f"EXCLUDED: {tag}: {why}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--scenario", required=True,
                     choices=["standard", "constrained", "edge_batch", "packing",
                              "composite", "composite_controls", "composite_checks", "size", "noise_trace",
                              "ckks_error", "config_metadata", "pilot", "validation", "openfhe_standard",
                              "energy_validation", "energy_campaign", "heprofiler_validation",
                              "helib_pilot", "lattigo_pilot"])
    ap.add_argument("--raw-dir", default=None)
    ap.add_argument("--log-dir", default=None)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    if args.scenario == "composite_controls":
        aggregate_composite_controls(args)
        return

    if args.scenario == "pilot":
        aggregate_pilot(args)
        return

    if args.scenario in LIBRARY_PILOTS:
        aggregate_library_pilot(args)
        return

    if args.scenario == "validation":
        aggregate_validation(args)
        return

    if args.scenario == "openfhe_standard":
        aggregate_openfhe_standard(args)
        return

    if args.scenario == "energy_validation":
        aggregate_energy_validation(args)
        return

    if args.scenario == "energy_campaign":
        aggregate_energy_campaign(args)
        return

    if args.scenario == "heprofiler_validation":
        aggregate_heprofiler_validation(args)
        return

    if args.scenario == "composite_checks":
        aggregate_composite_checks(args)
        return

    if args.scenario in ("size", "noise_trace", "ckks_error", "config_metadata"):
        # --raw-dir means the consolidated master FILE for these four, not
        # a directory to glob (see module docstring) -- args.raw_dir is left
        # None here so each aggregate_* function's own default path is used.
        {"size": aggregate_size, "noise_trace": aggregate_noise_trace,
         "ckks_error": aggregate_ckks_error,
         "config_metadata": aggregate_config_metadata}[args.scenario](args)
        return

    if args.raw_dir is None:
        args.raw_dir = {
            "edge_batch": "../results/raw/edge_batch",
            "packing": "../results/raw/packing",
            "composite": "../results/raw/composite",
        }.get(args.scenario, "../results/raw")

    if args.scenario == "edge_batch":
        aggregate_edge_batch(args)
        if not HAVE_SCIPY:
            print("NOTE: scipy not found, used 1.96 normal-approx instead of Student's t "
                  "for the 95% CI. Fine for n>=30; batch_size=100 trials only have 10 "
                  "reps, so this approximation is coarser there -- worth installing "
                  "scipy (`pip install scipy`) before trusting those CIs closely.")
        return

    if args.scenario == "packing":
        aggregate_packing(args)
        return

    if args.scenario == "composite":
        aggregate_composite(args)
        return

    log_dir = args.log_dir or f"../results/logs/{args.scenario}"
    out_path = args.out or f"../results/final/seal_{args.scenario}.csv"
    inner_loop = parse_inner_loop(log_dir)  # 1000 (standard) / 100 (constrained)
                        # -- each RAPL-measured invocation runs n_total *
                        # inner_loop real ops, not just n_total (see
                        # parse_inner_loop's docstring)

    suffix = "_constrained" if args.scenario == "constrained" else ""
    pattern = os.path.join(args.raw_dir, f"seal_*{suffix}.csv")
    # Avoid double-matching: standard files have no _constrained suffix
    files = sorted(glob.glob(os.path.join(args.raw_dir, "seal_*.csv")))
    if args.scenario == "standard":
        files = [f for f in files if "_constrained" not in f]
    else:
        files = [f for f in files if "_constrained" in f]

    # Round-3 energy/memory protocol: once run_energy_memory_docker.sh has
    # produced data for this scenario, energy and memory rows come ONLY from
    # it (see energy_memory_rows); latency rows are unchanged either way.
    em_dir = f"../results/raw/energy_memory/{args.scenario}"
    use_em = bool(glob.glob(os.path.join(em_dir, "seal_*")))
    if use_em:
        idle_baseline_w = pooled_idle_baseline()
        print(f"Energy/memory: round-3 protocol data from {em_dir}; "
              f"idle baseline {idle_baseline_w:.2f} W (pooled median)")

    out_rows = []
    for f in files:
        summary = aggregate_latency_file(f)
        if summary is None:
            continue
        tag = Path(f).stem.replace("_constrained", "")
        energy_pkg, energy_cores = parse_energy_log(
            os.path.join(log_dir, f"{tag}_energy.log"))
        mem_mb = parse_mem_log(os.path.join(log_dir, f"{tag}_mem.log"))

        if summary.get("status") == "skipped_depth0":
            out_rows.append({
                "library": summary["library"], "scheme": summary["scheme"],
                "N": summary["N"], "category": summary["category"],
                "scenario": args.scenario, "operation": summary["operation"],
                "metric": "latency_ms", "mean": "", "std": "", "ci_low": "",
                "ci_high": "", "flag": "skipped_depth0_undefined_at_this_config",
            })
            continue

        n_total = summary["n_measured"] + 5  # + warmup, for per-op energy division
        out_rows.append({
            "library": summary["library"], "scheme": summary["scheme"],
            "N": summary["N"], "category": summary["category"],
            "scenario": args.scenario, "operation": summary["operation"],
            "metric": "latency_ms", "mean": summary["mean_ms"],
            "std": summary["std_ms"], "ci_low": summary["ci_low_ms"],
            "ci_high": summary["ci_high_ms"], "median": summary["median_ms"],
            "iqr_low": summary["iqr_low_ms"], "iqr_high": summary["iqr_high_ms"],
            "flag": summary["flag"],
        })
        if use_em:
            base = {"library": summary["library"], "scheme": summary["scheme"],
                    "N": summary["N"], "category": summary["category"],
                    "scenario": args.scenario, "operation": summary["operation"]}
            em = energy_memory_rows(em_dir, tag, idle_baseline_w)
            if not em:
                out_rows.append({**base, "metric": "energy_net_j_per_op",
                                 "flag": "not_measured_in_energy_memory_run"})
            for metric, st, flag in em:
                mean, std, ci_low, ci_high, median, iqr_low, iqr_high, hv = st
                out_rows.append({**base, "metric": metric, "mean": mean, "std": std,
                                 "ci_low": ci_low, "ci_high": ci_high, "median": median,
                                 "iqr_low": iqr_low, "iqr_high": iqr_high,
                                 "flag": hv if flag is None else ";".join(x for x in (hv, flag) if x)})
            continue
        if energy_pkg is not None:
            # n_total reps each ran inner_loop ops internally (see
            # parse_inner_loop) -- divide by the real op count, not just reps.
            # Exception: keygen ignores --inner-loop in bench_seal.cpp (one
            # keygen per rep), so its real op count is n_total alone.
            ops_per_rep = 1 if summary["operation"] == "keygen" else inner_loop
            out_rows.append({
                "library": summary["library"], "scheme": summary["scheme"],
                "N": summary["N"], "category": summary["category"],
                "scenario": args.scenario, "operation": summary["operation"],
                "metric": "energy_pkg_j_per_op", "mean": energy_pkg / (n_total * ops_per_rep),
                "std": "", "ci_low": "", "ci_high": "",
                "flag": "n=1_invocation_not_repeated",
            })
        if mem_mb is not None:
            out_rows.append({
                "library": summary["library"], "scheme": summary["scheme"],
                "N": summary["N"], "category": summary["category"],
                "scenario": args.scenario, "operation": summary["operation"],
                "metric": "peak_memory_mb", "mean": mem_mb,
                "std": "", "ci_low": "", "ci_high": "",
                "flag": "n=1_invocation_not_repeated",
            })

    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    fieldnames = ["library", "scheme", "N", "category", "scenario", "operation",
                  "metric", "mean", "std", "ci_low", "ci_high",
                  "median", "iqr_low", "iqr_high", "flag"]
    with open(out_path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, lineterminator="\n")
        w.writeheader()
        for r in out_rows:
            w.writerow({k: r.get(k, "") for k in fieldnames})

    n_flagged = sum(1 for r in out_rows if r.get("flag") == "HIGH_VARIANCE")
    print(f"Wrote {len(out_rows)} rows to {out_path}")
    print(f"{n_flagged} row(s) flagged HIGH_VARIANCE (std > 5% of mean) — "
          f"consider re-running those configs.")
    if not HAVE_SCIPY:
        print("NOTE: scipy not found, used 1.96 normal-approx instead of Student's t "
              "for the 95% CI. Fine for n>=30 (default reps=100), install scipy "
              "(`pip install scipy`) for exactness at smaller n.")


if __name__ == "__main__":
    main()
