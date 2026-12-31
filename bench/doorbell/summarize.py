#!/usr/bin/env python3
"""Validate raw per-drive samples and summarize batching against Refill."""
import csv
import sys
from collections import defaultdict
from math import ceil
from statistics import mean, median

SIZES = (256, 512, 1024)
POLICIES = ("refill", "db32", "db64", "db128")
expected = {(r, p, n) for r in range(3) for p in POLICIES for n in SIZES}
groups = defaultdict(list)
for row in csv.DictReader(sys.stdin):
    key = int(row["round"]), row["policy"], int(row["count"])
    if key not in expected or int(row["sample"]) != len(groups[key]):
        raise ValueError(f"unexpected, duplicate, or unordered sample: {row}")
    vals = {k: float(v) for k, v in row.items()
            if k not in ("policy", "round", "count", "sample")}
    if any(v < 0 for v in vals.values()) or vals["total_us"] <= 0:
        raise ValueError(row)
    if vals["pages"] != key[2] or vals["sq_db"] < 1 or vals["cq_db"] < 1:
        raise ValueError(row)
    if vals["empty_rounds"] >= vals["cq_rounds"]:
        raise ValueError(row)
    groups[key].append(vals)
    if len(groups[key]) > 200:
        raise ValueError(f"too many samples: {key}")
if groups.keys() != expected or any(len(g) != 200 for g in groups.values()):
    raise ValueError("incomplete samples, expected 3 rounds × 4 policies × 3 sizes × 200")
for r in range(3):
    for n in SIZES:
        refill = groups[r, "refill", n]
        for policy in POLICIES[1:]:
            test = groups[r, policy, n]
            for field in ("sq_db", "cq_db"):
                if mean(x[field] for x in test) > mean(x[field] for x in refill):
                    raise ValueError(f"{policy} increased {field} versus refill in round {r}, count {n}")


def percentile(rows, field, p):
    return sorted(x[field] for x in rows)[ceil(len(rows) * p / 100) - 1]


out = csv.writer(sys.stdout, lineterminator="\n")
out.writerow(["count", "policy", "total_p50_us", "total_p99_us", "finish_p50_us",
              "sq_db_mean", "cq_db_mean", "empty_rounds_mean", "p50_gain_vs_refill_pct",
              "p99_gain_vs_refill_pct", "rounds_faster_p50"])
for n in SIZES:
    for policy in POLICIES:
        rounds = [groups[r, policy, n] for r in range(3)]
        allrows = sum(rounds, [])
        p50 = median(percentile(g, "total_us", 50) for g in rounds)
        p99 = median(percentile(g, "total_us", 99) for g in rounds)
        f50 = median(percentile(g, "finish_us", 50) for g in rounds)
        base = [groups[r, "refill", n] for r in range(3)]
        p50gain = median(100 * (1 - percentile(g, "total_us", 50) /
                                percentile(b, "total_us", 50)) for g, b in zip(rounds, base))
        p99gain = median(100 * (1 - percentile(g, "total_us", 99) /
                                percentile(b, "total_us", 99)) for g, b in zip(rounds, base))
        wins = sum(percentile(g, "total_us", 50) < percentile(b, "total_us", 50)
                   for g, b in zip(rounds, base))
        out.writerow([n, policy, f"{p50:.4f}", f"{p99:.4f}", f"{f50:.4f}",
                      f"{mean(x['sq_db'] for x in allrows):.4f}",
                      f"{mean(x['cq_db'] for x in allrows):.4f}",
                      f"{mean(x['empty_rounds'] for x in allrows):.4f}",
                      f"{p50gain:.4f}", f"{p99gain:.4f}", wins])
